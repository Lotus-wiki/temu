"""三级生成流水线:run 状态、brainstorm、违禁词过滤、风格槽、量产执行。"""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from temu_pod import gen_pipeline, image_gen
from temu_pod.settings import ImageProvider


def _provider() -> ImageProvider:
    return ImageProvider(
        name="agnes-25",
        base_url="https://api.agnes-ai.cn/v1",
        model="agnes-image-2.5-flash",
        api_key="k",
        chat_model="agnes-2.0-flash",
    )


def _png_1536() -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (1536, 1024), (10, 120, 60)).save(buffer, "PNG")
    return buffer.getvalue()


def _ok_result(png: bytes = b"") -> image_gen.GenerateResult:
    return image_gen.GenerateResult(True, png_bytes=png or _png_1536())


def _make_run(tmp_path: Path, **overrides) -> dict:
    run = gen_pipeline.create_run(tmp_path, "圣诞节,地垫", auto=False)
    run.update(overrides)
    return run


# ---- run 状态文件 ----


def test_run_lifecycle_and_resume(tmp_path):
    run = gen_pipeline.create_run(tmp_path, "seed", auto=False)
    assert run["stage"] == "themes"
    loaded = gen_pipeline.load_run(tmp_path, run["runId"])
    assert loaded["seed"] == "seed"

    gen_pipeline.confirm_themes(
        loaded, [{"name": "圣诞精灵", "prompt": "christmas gnomes"}]
    )
    gen_pipeline.save_run(tmp_path, loaded)  # 层间确认后落盘(路由层负责)
    assert loaded["stage"] == "subjects"
    assert loaded["themes"][0]["id"] == 1

    gen_pipeline.confirm_subjects(
        loaded,
        [{"name": "抱礼物的地精", "prompt": "gnome holding gifts", "themeId": 1, "themeName": "圣诞精灵"}],
    )
    gen_pipeline.save_run(tmp_path, loaded)
    assert loaded["stage"] == "mass"
    assert loaded["subjects"][0]["master"] is False

    # 层间中断:重新加载,状态还在
    again = gen_pipeline.load_run(tmp_path, run["runId"])
    assert again["subjects"][0]["name"] == "抱礼物的地精"

    with pytest.raises(ValueError):
        gen_pipeline.load_run(tmp_path, "../evil")


# ---- Stage 1 ----


def test_brainstorm_themes_parses_json(monkeypatch):
    def fake_chat(provider, messages, images=None, timeout=60.0):
        assert "POD" in messages[0]["content"]
        return image_gen.ChatResult(True, '前言 [{"name": "雪地精灵", "prompt": "snow gnomes"}, {"name": "x", "prompt": ""}] 后记')

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    outcome = gen_pipeline.brainstorm_themes(_provider(), "圣诞节")
    assert outcome["themes"] == [
        {"name": "雪地精灵", "prompt": "snow gnomes", "promptCn": ""}
    ]  # 缺 prompt 的被丢弃
    assert outcome["error"] is None


def test_brainstorm_themes_retry_then_give_up(monkeypatch):
    calls = {"n": 0}

    def flaky(provider, messages, images=None, timeout=60.0):
        calls["n"] += 1
        return image_gen.ChatResult(True, "不是 json")

    monkeypatch.setattr(image_gen, "chat_completion", flaky)
    outcome = gen_pipeline.brainstorm_themes(_provider(), "x")
    assert outcome["themes"] == [] and outcome["error"]
    assert calls["n"] == 2  # 解析失败重试一次再降级


def test_brainstorm_themes_chat_failure_is_soft(monkeypatch):
    monkeypatch.setattr(
        image_gen, "chat_completion", lambda *a, **k: image_gen.ChatResult(False, error="网络错误")
    )
    outcome = gen_pipeline.brainstorm_themes(_provider(), "x")
    assert outcome["themes"] == [] and outcome["error"] == "网络错误"


# ---- Stage 2 ----


def test_brainstorm_subjects_blocked_filter(monkeypatch):
    def fake_chat(provider, messages, images=None, timeout=60.0):
        return image_gen.ChatResult(
            True,
            '[{"name": "地精", "prompt": "cute gnome"},'
            ' {"name": "迪士尼联名款", "prompt": "disney style pattern"},'
            ' {"name": "普通雪花", "prompt": "snowflake, promo 促销"}]',
        )

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    result = gen_pipeline.brainstorm_subjects(
        _provider(), {"name": "圣诞", "prompt": "x"}, ("迪士尼", "促销")
    )
    assert [s["name"] for s in result["subjects"]] == ["地精"]
    assert [r["name"] for r in result["rejected"]] == ["迪士尼联名款", "普通雪花"]
    assert result["rejected"][0]["words"] == ["迪士尼"]


def test_brainstorm_subjects_chat_failure_returns_error(monkeypatch):
    monkeypatch.setattr(
        image_gen, "chat_completion", lambda *a, **k: image_gen.ChatResult(False, error="429 限额")
    )
    result = gen_pipeline.brainstorm_subjects(_provider(), {"name": "t", "prompt": "p"}, ())
    assert result["subjects"] == [] and result["error"] == "429 限额"


# ---- 风格槽 ----


def _run_with_subjects(tmp_path, master=False):
    run = _make_run(tmp_path)
    gen_pipeline.confirm_themes(run, [{"name": "圣诞精灵", "prompt": "gnomes"}])
    gen_pipeline.confirm_subjects(
        run,
        [{"name": "地精", "prompt": "cute gnome", "themeId": 1, "themeName": "圣诞精灵", "master": master}],
    )
    return run


def test_build_slots_from_llm(tmp_path, monkeypatch):
    slots = [
        {"style": s, "composition": image_gen.COMPOSITION_MODIFIERS[i], "color": image_gen.COLOR_MODIFIERS[i]}
        for i, s in enumerate(image_gen.STYLE_MODIFIERS[:6])
    ]

    monkeypatch.setattr(
        image_gen, "chat_completion", lambda *a, **k: image_gen.ChatResult(True, json.dumps(slots))
    )
    run = _run_with_subjects(tmp_path)
    chosen = gen_pipeline.build_slots(_provider(), run)
    assert chosen == slots
    assert run["styleSlots"] == slots


@pytest.mark.parametrize(
    "bad",
    [
        [{"style": "self-invented style", "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]}] * 6,
        [{"style": image_gen.STYLE_MODIFIERS[0], "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]}] * 6,  # 画风重复
        "not-json",
    ],
)
def test_build_slots_falls_back_to_global(bad, tmp_path, monkeypatch):
    payload = bad if isinstance(bad, str) else json.dumps(bad)
    monkeypatch.setattr(image_gen, "chat_completion", lambda *a, **k: image_gen.ChatResult(True, payload))
    run = _run_with_subjects(tmp_path)
    chosen = gen_pipeline.build_slots(_provider(), run)
    assert chosen == gen_pipeline.GLOBAL_SLOTS


def test_slot_prompt_is_deterministic():
    slot = gen_pipeline.GLOBAL_SLOTS[2]
    a = gen_pipeline.slot_prompt({"prompt": "cute gnome"}, slot)
    b = gen_pipeline.slot_prompt({"prompt": "cute gnome"}, slot)
    assert a == b
    assert a.startswith("cute gnome, ")
    assert all(slot[k] in a for k in ("style", "composition", "color"))


def test_slot_label_is_chinese():
    label = gen_pipeline.slot_label(gen_pipeline.GLOBAL_SLOTS[0])
    assert label == "水彩画风 · 特写留白 · 酒红芥末金"
    # 全部内置槽都能出中文标签(映射与词库一一对应)
    for slot in gen_pipeline.GLOBAL_SLOTS:
        for key, labels in (
            ("style", gen_pipeline.STYLE_LABELS),
            ("composition", gen_pipeline.COMPOSITION_LABELS),
            ("color", gen_pipeline.COLOR_LABELS),
        ):
            assert slot[key] in labels, (key, slot[key])


def test_default_theme_cards_are_complete():
    assert len(gen_pipeline.DEFAULT_THEME_CARDS) >= 4
    for card in gen_pipeline.DEFAULT_THEME_CARDS:
        assert card["name"] and card["prompt"] and card["promptCn"]


def test_themes_and_subjects_carry_prompt_cn(monkeypatch):
    def fake_chat(provider, messages, images=None, timeout=60.0):
        if "差异化主题" in messages[0]["content"]:
            payload = [{"name": "雪地精灵", "prompt": "snow gnomes", "promptCn": "雪地里的圣诞小精灵"}]
        else:
            payload = [{"name": "地精", "prompt": "cute gnome", "promptCn": "抱着礼物的圣诞地精"}]
        return image_gen.ChatResult(True, json.dumps(payload))

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    provider = _provider()
    outcome = gen_pipeline.brainstorm_themes(provider, "x")
    assert outcome["themes"][0]["promptCn"] == "雪地里的圣诞小精灵"

    subjects = gen_pipeline.brainstorm_subjects(
        provider, {"name": "t", "prompt": "p"}, ()
    )
    assert subjects["subjects"][0]["promptCn"] == "抱着礼物的圣诞地精"


# ---- Stage 3 ----


def test_run_mass_happy_path_with_tags(tmp_path, monkeypatch):
    run = _run_with_subjects(tmp_path)
    run["styleSlots"] = gen_pipeline.GLOBAL_SLOTS

    def gen(prompt, ref_b64=None):
        return _ok_result()

    saves = []
    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: saves.append(1), interval_s=0, generate=gen)

    subject = run["subjects"][0]
    assert len(subject["slots"]) == 6
    assert all(slot["status"] == "ok" for slot in subject["slots"].values())
    assert run["stage"] == "done"
    assert run["massSummary"] == {"ok": 6, "total": 6}
    assert len(saves) == 7  # 6 张 + 最终一次

    out_dir = next((tmp_path / "20261124").parent.glob("20*/*.png"), None) or next(tmp_path.glob("20*/*.png"))
    records = json.loads((out_dir.parent / "manifest.json").read_text("utf-8"))
    pipeline_records = [r for r in records if r.get("pipeline") == run["runId"]]
    assert len(pipeline_records) == 6
    for r in pipeline_records:
        assert r["theme"] == "圣诞精灵"
        assert r["subject"] == "地精"
        assert 1 <= r["slot"] <= 6
        assert r["status"] == "ok"


def test_run_mass_single_failure_continues_and_resumes(tmp_path, monkeypatch):
    run = _run_with_subjects(tmp_path)
    run["styleSlots"] = gen_pipeline.GLOBAL_SLOTS
    calls = {"n": 0}

    def gen(prompt, ref_b64=None):
        calls["n"] += 1
        if calls["n"] == 2:
            return image_gen.GenerateResult(False, error="内容审核拒绝")
        return _ok_result()

    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=gen)
    slots = run["subjects"][0]["slots"]
    assert slots["2"]["status"] == "failed"
    assert sum(1 for s in slots.values() if s["status"] == "ok") == 5
    assert run["massSummary"] == {"ok": 5, "total": 6}

    # 断点续跑:失败的槽重试,成功的 5 槽不再调用生成
    calls["n"] = 0
    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=gen)
    assert calls["n"] == 1  # 只补跑第 2 槽
    assert all(s["status"] == "ok" for s in run["subjects"][0]["slots"].values())


def test_run_mass_master_mode_uses_reference(tmp_path):
    run = _run_with_subjects(tmp_path, master=True)
    run["styleSlots"] = gen_pipeline.GLOBAL_SLOTS
    seen_refs: list = []

    def gen(prompt, ref_b64=None):
        seen_refs.append(ref_b64)
        return _ok_result()

    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=gen)
    # 第 1 槽无参考;后 5 槽带参考(继承第 1 槽产物)
    assert seen_refs[0] is None
    assert all(ref for ref in seen_refs[1:])
    assert len({ref for ref in seen_refs[1:]}) == 1  # 同一张定妆照

    subject = run["subjects"][0]
    records = json.loads(
        (tmp_path / next(d.name for d in tmp_path.iterdir() if d.is_dir() and d.name[0].isdigit()) / "manifest.json").read_text("utf-8")
    )
    masters = [r for r in records if r.get("pipeline") == run["runId"] and r.get("slot") == 1]
    assert masters and masters[0]["file"] == subject["slots"]["1"]["file"]

    # 续跑时参考图从 _refs 复用,不重新生成第 1 槽
    calls = {"n": 0}

    def counting_gen(prompt, ref_b64=None):
        calls["n"] += 1
        return _ok_result()

    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=counting_gen)
    assert calls["n"] == 0  # 全部已完成,零调用


# ---- 风格槽编辑与停止 ----


def test_normalize_slots_input():
    good = [
        {"style": image_gen.STYLE_MODIFIERS[0], "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]}
    ]
    assert gen_pipeline.normalize_slots_input(good) == [
        {"style": image_gen.STYLE_MODIFIERS[0], "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]}
    ]
    assert gen_pipeline.normalize_slots_input([]) is None
    assert gen_pipeline.normalize_slots_input(good * 13) is None  # 超 12
    bad = [{"style": "不存在的风", "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]}]
    assert gen_pipeline.normalize_slots_input(bad) is None


def test_run_mass_stops_on_flag(tmp_path):
    run = _run_with_subjects(tmp_path)
    run["styleSlots"] = gen_pipeline.GLOBAL_SLOTS
    calls = {"n": 0}

    def gen(prompt, ref_b64=None):
        calls["n"] += 1
        if calls["n"] == 3:
            run["stopRequested"] = True  # 模拟用户点了取消量产
        return _ok_result()

    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=gen)
    assert calls["n"] == 3  # 第 3 张后置标志,没有继续
    assert run["massRunning"] is False
    assert run["stage"] == "mass"  # 停在中途,stage 不标 done,可续跑
    assert run["massError"] == "已手动停止"
    done = sum(1 for s in run["subjects"][0]["slots"].values() if s.get("status") == "ok")
    assert done == 3

    # 续跑:清掉停止标志后接着跑完
    run.pop("stopRequested")
    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=gen)
    assert run["stage"] == "done"
    assert all(s["status"] == "ok" for s in run["subjects"][0]["slots"].values())


def test_style_example_name_and_prompt():
    name = gen_pipeline.style_example_name(image_gen.STYLE_MODIFIERS[0])
    assert name == "0-transparent-watercolor-wet-on-wet-bleedi.png"
    assert "gnome" in gen_pipeline.style_example_prompt(image_gen.STYLE_MODIFIERS[0])


# ---- 看图出主题(多模态) ----


def test_chat_completion_sends_images(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}}]})

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    result = image_gen.chat_completion(
        _provider(), [{"role": "user", "content": "看图"}], images=["data:image/png;base64,QUJD"]
    )
    assert result.ok
    content = seen["json"]["messages"][0]["content"]
    assert content[0] == {"type": "text", "text": "看图"}
    assert content[1] == {"type": "image_url", "image_url": {"url": "data:image/png;base64,QUJD"}}


def test_brainstorm_themes_with_reference(monkeypatch):
    seen: dict = {}

    def fake_chat(provider, messages, images=None, timeout=60.0):
        seen["images"] = images
        seen["prompt"] = messages[0]["content"]
        return image_gen.ChatResult(True, '[{"name": "参考图主题", "prompt": "from ref", "promptCn": "由图而生"}]')

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    outcome = gen_pipeline.brainstorm_themes(_provider(), "", ref_b64="QUJD")
    assert outcome["themes"][0]["name"] == "参考图主题"
    assert seen["images"] == ["data:image/png;base64,QUJD"]
    assert "参考上传图片" in seen["prompt"]


def test_brainstorm_themes_without_reference_sends_no_images(monkeypatch):
    seen: dict = {}

    def fake_chat(provider, messages, images=None, timeout=60.0):
        seen["images"] = images
        return image_gen.ChatResult(True, '[{"name": "t", "prompt": "p", "promptCn": "c"}]')

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    gen_pipeline.brainstorm_themes(_provider(), "种子")
    assert seen["images"] is None


# ---- 纯 2D 平面硬约束 ----


def test_slot_prompt_appends_flat_2d_modifier():
    prompt = gen_pipeline.slot_prompt({"prompt": "cute gnome"}, gen_pipeline.GLOBAL_SLOTS[0])
    assert prompt.endswith(image_gen.NO_WHITE_BG_MODIFIER)
    assert image_gen.FLAT_2D_MODIFIER in prompt
    assert "no 3D render" in prompt


def test_vary_prompt_appends_flat_2d_modifier():
    import random as _random

    varied = image_gen.vary_prompt("xmas tree", rng=_random.Random(1))
    assert image_gen.FLAT_2D_MODIFIER in varied


def test_style_example_prompt_is_flat_2d():
    assert image_gen.FLAT_2D_MODIFIER in gen_pipeline.style_example_prompt(image_gen.STYLE_MODIFIERS[0])


def test_llm_prompts_require_flat_2d():
    assert "2D 平面" in gen_pipeline._THEME_PROMPT
    assert "2D 平面" in gen_pipeline._SUBJECT_PROMPT
    assert "2D 平面画风" in gen_pipeline._SLOT_PROMPT


# ---- 词库 2.0:props/scene 与组装配方 ----


def test_slot_prompt_assembles_full_recipe():
    subject = {
        "prompt": "a red fox mid-leap",
        "story": "racing home before the storm",
        "props": ["acorns", "pinecones", "a hedgehog"],
        "scene": "misty birch forest, foreground ferns",
    }
    prompt = gen_pipeline.slot_prompt(subject, gen_pipeline.GLOBAL_SLOTS[0])
    assert prompt.startswith("story moment: racing home before the storm")  # 故事打头
    assert "a red fox mid-leap" in prompt
    assert "story-relevant elements: acorns, pinecones, a hedgehog" in prompt
    assert "scene: misty birch forest, foreground ferns" in prompt
    assert image_gen.FLAT_2D_MODIFIER in prompt
    # 老形态(无 props/scene)也能工作
    bare = gen_pipeline.slot_prompt({"prompt": "a fox"}, gen_pipeline.GLOBAL_SLOTS[0])
    assert bare.startswith("a fox")
    assert "secondary elements" not in bare


def test_subjects_keep_props_and_scene(monkeypatch):
    def fake_chat(provider, messages, images=None, timeout=60.0):
        return image_gen.ChatResult(
            True,
            '[{"name": "狐狸", "prompt": "a red fox mid-leap", '
            '"story": "racing home before the storm while a hedgehog watches", '
            '"props": ["acorns", "mushrooms"], "scene": "misty birch forest", '
            '"storyCn": "赶在暴雨前回家,刺猬在旁围观", "promptCn": "跃起的狐狸"}]',
        )

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    result = gen_pipeline.brainstorm_subjects(_provider(), {"name": "秋日", "prompt": "x"}, ())
    subject = result["subjects"][0]
    assert subject["story"].startswith("racing home")
    assert subject["storyCn"].startswith("赶在暴雨前")
    assert subject["props"] == ["acorns", "mushrooms"]
    assert subject["scene"] == "misty birch forest"

    run = _run_with_subjects(__import__("pathlib").Path(__import__("tempfile").mkdtemp()))
    gen_pipeline.confirm_subjects(
        run, [{"name": "狐狸", "prompt": "a fox", "props": ["acorns"], "scene": "s", "themeId": 1}]
    )
    assert run["subjects"][0]["props"] == ["acorns"]


def test_llm_subject_prompt_asks_for_props_and_scene():
    assert "story" in gen_pipeline._SUBJECT_PROMPT
    assert "props" in gen_pipeline._SUBJECT_PROMPT
    assert "scene" in gen_pipeline._SUBJECT_PROMPT
    assert "小故事" in gen_pipeline._SUBJECT_PROMPT


def test_subjects_story_only_without_prompt(monkeypatch):
    """新 schema 下 LLM 可能只给 story 不给 prompt,主体不能因此被丢弃。"""
    def fake_chat(provider, messages, images=None, timeout=60.0):
        return image_gen.ChatResult(
            True,
            '[{"name": "松鼠", "story": "racing home with an acorn", "props": ["leaves"], "scene": "forest"}]',
        )

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    result = gen_pipeline.brainstorm_subjects(_provider(), {"name": "秋日", "prompt": "x"}, ())
    assert len(result["subjects"]) == 1
    assert result["subjects"][0]["story"].startswith("racing")

    run = _run_with_subjects(__import__("pathlib").Path(__import__("tempfile").mkdtemp()))
    gen_pipeline.confirm_subjects(run, [{"name": "松鼠", "story": "racing home", "themeId": 1}])
    assert len(run["subjects"]) == 1
    prompt = gen_pipeline.slot_prompt(run["subjects"][0], gen_pipeline.GLOBAL_SLOTS[0])
    assert prompt.startswith("story moment: racing home")


def test_no_white_bg_constraint_everywhere():
    """纯白底约束与 2D 约束成对出现在所有 prompt 出口。"""
    assert image_gen.NO_WHITE_BG_MODIFIER in gen_pipeline.slot_prompt(
        {"prompt": "a fox"}, gen_pipeline.GLOBAL_SLOTS[0]
    )
    import random as _random

    assert image_gen.NO_WHITE_BG_MODIFIER in image_gen.vary_prompt("x", rng=_random.Random(1))
    assert image_gen.NO_WHITE_BG_MODIFIER in gen_pipeline.style_example_prompt(image_gen.STYLE_MODIFIERS[0])
    assert "不要纯白" in gen_pipeline._SUBJECT_PROMPT


# ---- 内容翼:分配与按翼 brainstorm ----


def test_allocate_themes_by_weight():
    buckets = [
        {"code": "a", "weight": 50},
        {"code": "b", "weight": 30},
        {"code": "c", "weight": 20},
        {"code": "d", "weight": 0},       # 权重 0 不参与
        {"code": "e", "weight": 10, "enabled": False},  # 禁用不参与
    ]
    alloc = gen_pipeline.allocate_themes(buckets, 10)
    assert alloc == {"a": 5, "b": 3, "c": 2}
    # 最大余数法:floor 后 b(0.9)、c(0.6) 各补 1
    assert gen_pipeline.allocate_themes(buckets, 3) == {"a": 1, "b": 1, "c": 1}
    assert gen_pipeline.allocate_themes([], 10) == {}


def test_allocate_default_buckets_20():
    from temu_pod.settings import DEFAULT_BUCKETS

    alloc = gen_pipeline.allocate_themes([dict(b.__dict__) for b in DEFAULT_BUCKETS], 20)
    assert sum(alloc.values()) == 20
    assert alloc["christmas"] == 4 and alloc["evergreen"] == 4  # 两个 20% 翼


def test_brainstorm_bucket_themes_scopes_prompt(monkeypatch):
    seen: dict = {}

    def fake_chat(provider, messages, images=None, timeout=60.0):
        seen["prompt"] = messages[0]["content"]
        return image_gen.ChatResult(True, '[{"name": "雪夜彩灯", "prompt": "snowy night lights", "promptCn": "雪夜彩灯"}]')

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    outcome = gen_pipeline.brainstorm_bucket_themes(
        _provider(), {"code": "christmas", "name": "圣诞", "scope": "彩灯/姜饼/雪夜器物"}, 3
    )
    assert "圣诞" in seen["prompt"] and "彩灯/姜饼/雪夜器物" in seen["prompt"]
    assert outcome["themes"][0]["bucket"] == "christmas"
    assert outcome["themes"][0]["bucketName"] == "圣诞"


def test_subject_prompt_scopes_props():
    assert "{scope}" in gen_pipeline._SUBJECT_PROMPT
    assert "内容范围" in gen_pipeline._SUBJECT_PROMPT


# ---- 产物原型 ----


def test_expand_subjects_per_archetype(monkeypatch):
    payloads = {
        "text": '[{"phrase": "Nice Butt", "name": "趣味标语", "promptCn": "趣味标语"}]',
        "symbol": '[{"name": "姜饼人", "prompt": "a gingerbread man", "promptCn": "姜饼人"}]',
        "allover": '[{"name": "圣诞纹样", "motifs": ["pine", "star", "bell"], "promptCn": "圣诞纹样"}]',
        "border": '[{"name": "冬青花环", "prompt": "holly wreath", "promptCn": "冬青花环"}]',
    }

    def fake_chat(provider, messages, images=None, timeout=60.0):
        content = messages[0]["content"]
        for code, payload in payloads.items():
            marker = {"text": "标语", "symbol": "符号款", "allover": "满铺纹样", "border": "边框款"}[code]
            if marker in content:
                return image_gen.ChatResult(True, payload)
        return image_gen.ChatResult(True, "[]")

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    theme = {"name": "圣诞", "prompt": "christmas"}
    for code, expect_key in (("text", "phrase"), ("symbol", "prompt"), ("allover", "motifs"), ("border", "prompt")):
        outcome = gen_pipeline.expand_subjects(
            _provider(), theme, {"code": code, "name": code}, 2, ()
        )
        assert len(outcome["subjects"]) == 1, code
        assert expect_key in outcome["subjects"][0]
        assert outcome["subjects"][0]["archetype"] == code


def test_variant_prompt_branches():
    text_p = gen_pipeline.variant_prompt({"archetype": "text", "phrase": "Nice Butt"}, 1)
    assert '"Nice Butt"' in text_p and "text fills 60%" in text_p
    sym_p = gen_pipeline.variant_prompt(
        {"archetype": "symbol", "prompt": "a gnome", "crafts": ["c1", "c2"]}, 2
    )
    assert "single bold icon" in sym_p and "c2" in sym_p  # 工艺轮转
    al_p = gen_pipeline.variant_prompt({"archetype": "allover", "motifs": ["pine", "star"]}, 1)
    assert "seamless repeating pattern of pine, star" in al_p
    bo_p = gen_pipeline.variant_prompt({"archetype": "border", "prompt": "holly"}, 1)
    assert "border frame" in bo_p and "empty solid-color center" in bo_p
    # 全部带双约束
    for p in (text_p, sym_p, al_p, bo_p):
        assert image_gen.FLAT_2D_MODIFIER in p and image_gen.NO_WHITE_BG_MODIFIER in p


def test_run_mass_archetype_variants(tmp_path):
    run = _run_with_subjects(tmp_path)
    run["subjects"][0].update(
        archetype="symbol", variants=3, crafts=["c1", "c2", "c3"], prompt="a gnome"
    )
    prompts = []

    def gen(prompt, ref_b64=None):
        prompts.append(prompt)
        return _ok_result()

    gen_pipeline.run_mass(tmp_path, _provider(), run, save=lambda r: None, interval_s=0, generate=gen)
    assert len(prompts) == 3  # 变体数 = 3 而不是 6
    assert run["massSummary"] == {"ok": 3, "total": 3}
    assert all("single bold icon" in p for p in prompts)
    assert "c1" in prompts[0] and "c2" in prompts[1] and "c3" in prompts[2]


def test_confirm_subjects_accepts_all_archetype_payloads():
    run = _run_with_subjects(__import__("pathlib").Path(__import__("tempfile").mkdtemp()))
    gen_pipeline.confirm_subjects(
        run,
        [
            {"name": "标语", "phrase": "Nice Butt", "archetype": "text", "variants": 3, "themeId": 1},
            {"name": "纹样", "motifs": ["pine"], "archetype": "allover", "variants": 4, "themeId": 1},
            {"name": "图标", "prompt": "a gnome", "archetype": "symbol", "variants": 4, "themeId": 1},
            {"name": "空壳", "archetype": "symbol", "themeId": 1},  # 无载荷,丢弃
        ],
    )
    assert [s["name"] for s in run["subjects"]] == ["标语", "纹样", "图标"]
