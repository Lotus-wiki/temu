"""AI 文生图模块:image_gen 的 provider 选择、请求载荷、质检与落盘编号。"""

from __future__ import annotations

import base64
import json
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from PIL import Image

from temu_pod import image_gen
from temu_pod.settings import ImageProvider


def _png_bytes(size: tuple[int, int] = (2496, 1664), mode: str = "RGB") -> bytes:
    image = Image.new(mode, size, (200, 30, 30, 255) if mode == "RGBA" else (200, 30, 30))
    buffer = BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue()


def _b64_result(png: bytes) -> httpx.Response:
    return httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(png).decode(), "url": None}]}
    )


def _agnes(model: str) -> ImageProvider:
    return ImageProvider(
        name="agnes", base_url="https://api.agnes-ai.cn/v1", model=model, api_key="k"
    )


# ---- 工具函数 ----


def test_slugify_ascii_and_fallback():
    assert image_gen.slugify("Cute Gnome, Warm Colors!", "x") == "cute-gnome-warm-colors"
    assert image_gen.slugify("雪人一家", "topic3") == "topic3"


def test_next_index_skips_gaps_and_ignores_junk(tmp_path):
    out = tmp_path / "gen"
    out.mkdir()
    (out / "003_a.png").write_bytes(b"x")
    (out / "007_b.png").write_bytes(b"x")
    (out / "manifest.json").write_text("[]", "utf-8")
    (out / "abc_c.png").write_bytes(b"x")  # 非数字前缀不参与编号
    assert image_gen.next_index(out) == 8


def test_next_index_recognizes_new_names(tmp_path):
    out = tmp_path / "gen"
    out.mkdir()
    (out / "202611230005.png").write_bytes(b"x")
    (out / "202611230009.png").write_bytes(b"x")
    (out / "010_legacy.png").write_bytes(b"x")  # 老命名也要认,不能从新号重开
    assert image_gen.next_index(out) == 11  # max(5, 9, 10) + 1


def test_migrate_legacy_names(tmp_path):
    root = tmp_path / "gen"
    day = root / "20261123"
    day.mkdir(parents=True)
    (day / "003_cute-gnome.png").write_bytes(b"x")
    (day / "007_red-truck.png").write_bytes(b"x")
    (day / "202611230001.png").write_bytes(b"x")  # 新命名不动
    (day / "manifest.json").write_text(
        json.dumps(
            [
                {"file": "003_cute-gnome.png", "status": "ok"},
                {"file": "202611230001.png", "status": "ok"},
            ]
        ),
        "utf-8",
    )

    renames = image_gen.migrate_legacy_names(root)
    assert renames == [("003_cute-gnome.png", "202611230003.png"), ("007_red-truck.png", "202611230007.png")]
    assert (day / "202611230003.png").is_file()
    assert (day / "202611230007.png").is_file()
    assert not (day / "003_cute-gnome.png").exists()
    # manifest 里的 file 字段同步成新名
    rows = json.loads((day / "manifest.json").read_text("utf-8"))
    assert rows[0]["file"] == "202611230003.png"
    assert rows[1]["file"] == "202611230001.png"
    # 幂等:再跑一遍什么都不动
    assert image_gen.migrate_legacy_names(root) == []


# ---- 归档 ----


def test_archive_days_moves_old_dirs_and_list_ignores_archive(tmp_path):
    root = tmp_path / "gen"
    old = root / "20261123"
    old.mkdir(parents=True)
    (old / "202611230001.png").write_bytes(b"x")
    (old / "manifest.json").write_text("[]", "utf-8")
    keep = root / "20991231"  # 假扮"今天":keep_today 只认真实日期,这里必然被挪走
    keep.mkdir()
    (keep / "209912310001.png").write_bytes(b"x")

    moved = image_gen.archive_days(root)
    assert moved == ["20261123", "20991231"]
    assert (root / "_archive" / "20261123" / "202611230001.png").is_file()
    assert (root / "_archive" / "20261123" / "manifest.json").is_file()
    assert not old.exists()
    # 图库列表不显示归档内容
    assert image_gen.list_files(root) == []
    # 幂等
    assert image_gen.archive_days(root) == []


def test_archive_days_keeps_today(tmp_path):
    from datetime import datetime, timezone

    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    root = tmp_path / "gen"
    (root / today).mkdir(parents=True)
    (root / "20261101").mkdir()
    (root / "_refs").mkdir()  # 非日期目录不碰

    assert image_gen.archive_days(root) == ["20261101"]
    assert (root / today).is_dir()
    assert (root / "_refs").is_dir()
    assert (root / "_archive" / "20261101").is_dir()


def test_check_image_scene_rgb_passes():
    assert image_gen.check_image(_png_bytes(), (2496, 1664)) == []


def test_check_image_rejects_wrong_size_and_oversize():
    problems = image_gen.check_image(_png_bytes((1024, 1024)), (2496, 1664))
    assert any("分辨率" in p for p in problems)
    assert image_gen.check_image(b"\x00" * (image_gen.MAX_BYTES + 1), (2496, 1664))


def test_check_image_accepts_opaque_rgba():
    """满幅场景图可能带不透明的 alpha 通道,不该被拒。"""
    assert image_gen.check_image(_png_bytes(mode="RGBA"), (2496, 1664)) == []


def test_check_image_rejects_nearly_transparent():
    image = Image.new("RGBA", (2496, 1664), (200, 30, 30, 0))
    buffer = BytesIO()
    image.save(buffer, "PNG")
    problems = image_gen.check_image(buffer.getvalue(), (2496, 1664))
    assert any("几乎全透明" in p for p in problems)


def test_output_dir_uses_utc_date(tmp_path):
    from datetime import datetime, timezone

    out = image_gen.output_dir(tmp_path, datetime(2026, 11, 23, tzinfo=timezone.utc))
    assert out == tmp_path / "20261123"
    assert out.is_dir()


# ---- provider 载荷 ----


def test_openai_payload(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(url=url, headers=headers, json=json, timeout=timeout)
        return _b64_result(_png_bytes((1536, 1024)))

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    provider = ImageProvider(name="openai", api_key="sk-test")
    gen = image_gen.make_generator(provider)
    assert type(gen).__name__ == "OpenAIGenerator"

    result = gen.generate("a snowman")
    assert result.ok
    assert seen["url"] == "https://api.openai.com/v1/images/generations"
    assert seen["headers"]["Authorization"] == "Bearer sk-test"
    assert seen["json"]["size"] == "1536x1024"
    assert seen["json"]["quality"] == "medium"
    assert seen["json"]["background"] == "transparent"
    assert "transparent" not in seen["json"]["prompt"]


def test_agnes_21_uses_tier_size_with_ratio(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json, timeout=timeout)
        return _b64_result(_png_bytes())

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.1-flash"))
    assert type(gen).__name__ == "AgnesGenerator"
    assert gen.expected_size == (1536, 1024)  # 默认 1K,交付 1536x1024

    result = gen.generate("a snowman")
    assert result.ok
    assert seen["json"]["size"] == "1K"
    assert seen["json"]["ratio"] == "3:2"
    assert seen["json"]["return_base64"] is True
    # 没有 response_format 顶层字段(agnes 放顶层会报错),也没有 quality/background
    assert "response_format" not in seen["json"]
    assert "quality" not in seen["json"]
    assert "background" not in seen["json"]
    assert seen["timeout"] == 300.0


def test_agnes_2k_tier(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return _b64_result(_png_bytes())

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.1-flash"), "2K")
    assert gen.expected_size == (2496, 1664)
    assert gen.generate("x").ok
    assert seen["json"]["size"] == "2K"


def test_agnes_1k_upscales_platform_output(monkeypatch):
    """平台 1K 原生输出 1248x832,生成器要放大成交付尺寸 1536x1024。"""

    def fake_post(url, headers, json, timeout):
        return _b64_result(_png_bytes((1248, 832)))

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    result = gen.generate("x")
    assert result.ok
    image = Image.open(BytesIO(result.png_bytes))
    assert image.size == (1536, 1024)


def test_agnes_2k_output_passes_through(monkeypatch):
    def fake_post(url, headers, json, timeout):
        return _b64_result(_png_bytes((2496, 1664)))

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "2K")
    result = gen.generate("x")
    image = Image.open(BytesIO(result.png_bytes))
    assert image.size == (2496, 1664)


def test_generator_rejects_unexpected_platform_size(monkeypatch):
    """平台返回既不是承诺档位也不是交付尺寸时,原样交回(由质检拦),不许乱缩放。"""

    def fake_post(url, headers, json, timeout):
        return _b64_result(_png_bytes((1024, 1024)))

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    result = gen.generate("x")
    image = Image.open(BytesIO(result.png_bytes))
    assert image.size == (1024, 1024)  # 保持原样,QC 会以尺寸不符拒收


def test_openai_rejects_2k_tier():
    with pytest.raises(ValueError, match="2K"):
        image_gen.make_generator(ImageProvider(name="openai", api_key="k"), "2K")


# ---- 提示词变体注入 ----


def test_vary_prompt_injects_modifiers():
    import random as _random

    rng = _random.Random(42)
    varied = image_gen.vary_prompt("christmas gnomes", rng=rng)
    assert varied.startswith("christmas gnomes, ")
    # 注入了风格/构图/色调三个修饰段(词库 2.0 的工艺短语本身含逗号,逐段验证)+ 纯 2D 后缀
    assert any(v in varied for v in image_gen.STYLE_MODIFIERS)
    assert any(v in varied for v in image_gen.COMPOSITION_MODIFIERS)
    assert any(v in varied for v in image_gen.COLOR_MODIFIERS)
    assert image_gen.FLAT_2D_MODIFIER in varied


def test_vary_prompt_differs_across_calls():
    import random as _random

    prompts = {
        image_gen.vary_prompt("christmas gnomes", rng=_random.Random(seed))
        for seed in range(20)
    }
    # 20 次注入至少产出 10 种不同 prompt(纯随机可能偶发重合,这个余量够大)
    assert len(prompts) >= 10


def test_vary_prompt_full_bleed():
    import random as _random

    varied = image_gen.vary_prompt("buffalo plaid", full_bleed=True, rng=_random.Random(1))
    assert image_gen.FULL_BLEED_MODIFIER in varied


def test_agnes_20_uses_exact_size():
    gen = image_gen.make_generator(_agnes("agnes-image-2.0-flash"))
    assert gen.expected_size == (1536, 1024)
    assert gen._size_payload == {"size": "1536x1024"}  # noqa: SLF001


def test_agnes_25_matches_21_sizes():
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    assert gen.expected_size == (1536, 1024)
    gen2k = image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "2K")
    assert gen2k.expected_size == (2496, 1664)


def test_make_generator_sniffs_base_url():
    provider = ImageProvider(name="relay-x", base_url="https://api.agnes-ai.cn/v1", api_key="k")
    assert type(image_gen.make_generator(provider)).__name__ == "AgnesGenerator"


def test_429_retries_once_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def fake_post(url, headers, json, timeout):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, headers={"Retry-After": "0"})
        return _b64_result(_png_bytes())

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    result = gen.generate("x")
    assert result.ok and result.attempts == 2


def test_429_exhausted_returns_error(monkeypatch):
    def fake_post(url, headers, json, timeout):
        return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"message": "限额"}})

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    result = gen.generate("x")
    assert not result.ok and "429" in result.error


def test_list_files_newest_first_with_dims(tmp_path):
    old = image_gen.output_dir(tmp_path / "root")
    new = image_gen.output_dir(tmp_path / "root")
    (old / "001_old.png").write_bytes(_png_bytes())
    (new / "002_new.png").write_bytes(_png_bytes())
    files = image_gen.list_files(tmp_path / "root")
    assert [f["name"] for f in files] == ["002_new.png", "001_old.png"]
    assert files[0]["width"] == 2496 and files[0]["height"] == 1664
    assert files[0]["url"].startswith("/api/gen-files/")
    assert image_gen.list_files(tmp_path / "missing") == []


@pytest.mark.parametrize(
    "name",
    [
        "../x.png",
        "a/b.png",
        "001_x.jpg",
        "x.png",
        "001_.png",
        "001_x.png.png",
        "001_x..png",
        "20261123.png",  # 只有日期没有序号
        "20261123001.png",  # 序号不足 4 位
        "20261123000101.png",  # 超长
    ],
)
def test_gen_file_rejects_bad_names(name):
    assert not image_gen.GEN_FILE_RE.match(name)


def test_gen_file_accepts_valid_names():
    assert image_gen.GEN_FILE_RE.match("202611230001.png")  # 新命名
    assert image_gen.GEN_FILE_RE.match("001_cute-gnome.png")  # 老命名兼容
    assert image_gen.GEN_FILE_RE.match("012_a-b-c.png")


# ---- 参考图(图生图) ----


def test_agnes_img2img_payload(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return _b64_result(_png_bytes())

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    result = gen.generate("keep the composition, change colors to blue silver", ref_b64="QUJD")
    assert result.ok
    # image 走 Data URI;base64 输出按文档放 extra_body.response_format
    assert seen["json"]["extra_body"]["image"] == ["data:image/png;base64,QUJD"]
    assert seen["json"]["extra_body"]["response_format"] == "b64_json"
    assert seen["json"]["size"] == "1K"  # 尺寸仍在顶层,默认 1K 档
    assert seen["json"]["return_base64"] is False  # 避免和 extra_body 双通道冲突


def test_openai_img2img_payload(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return _b64_result(_png_bytes((1536, 1024)))

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(ImageProvider(name="openai", api_key="k"))
    result = gen.generate("variant", ref_b64="QUJD")
    assert result.ok
    assert seen["json"]["image"] == "QUJD"


def test_agnes_txt2img_has_no_extra_body(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return _b64_result(_png_bytes())

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"))
    assert gen.generate("plain").ok
    assert "extra_body" not in seen["json"]
    assert seen["json"]["return_base64"] is True


# ---- 比例与档位(image-2 式核心能力) ----


def test_agnes_ratio_payload_and_sizes(monkeypatch):
    seen: dict = {}

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return _b64_result(_png_bytes())

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "1K", "16:9")
    assert gen.expected_size == (1312, 736)  # 文档 1K 16:9 尺寸表
    assert gen.generate("x").ok
    assert seen["json"]["size"] == "1K"
    assert seen["json"]["ratio"] == "16:9"

    gen2k = image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "2K", "16:9")
    assert gen2k.expected_size == (2624, 1472)  # 2K 翻倍
    portrait = image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "1K", "9:16")
    assert portrait.expected_size == (736, 1312)


def test_agnes_1k_3x2_keeps_legacy_deliver():
    gen = image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "1K", "3:2")
    assert gen._raw_size == (1248, 832)
    assert gen.expected_size == (1536, 1024)  # 老约定不动


def test_agnes_rejects_bad_ratio():
    import pytest

    with pytest.raises(ValueError):
        image_gen.make_generator(_agnes("agnes-image-2.5-flash"), "1K", "5:4")


def test_openai_ratio_mapping():
    square = image_gen.make_generator(ImageProvider(name="openai", api_key="k"), "1K", "1:1")
    assert square.expected_size == (1024, 1024)
    tall = image_gen.make_generator(ImageProvider(name="openai", api_key="k"), "1K", "2:3")
    assert tall.expected_size == (1024, 1536)

    import pytest

    with pytest.raises(ValueError, match="1:1 / 3:2 / 2:3"):
        image_gen.make_generator(ImageProvider(name="openai", api_key="k"), "1K", "16:9")


def test_vary_prompt_fixed_style():
    import random as _random

    varied = image_gen.vary_prompt(
        "xmas tree", rng=_random.Random(1), style=image_gen.STYLE_MODIFIERS[0]
    )
    assert image_gen.STYLE_MODIFIERS[0] in varied
