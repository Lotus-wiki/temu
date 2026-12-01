"""三级图案生成流水线:主题 brainstorm -> 主体展开 -> 6 风格槽量产。

设计见 openspec/changes/add-gen-pipeline/design.md。要点:
- 一次运行 = data/gen_pipeline/<runId>.json,层间确认就是改文件里对应段,断点续跑
- 主题库是持久资产(settings.db),run 只引用主题内容快照(改名不脏历史标签)
- 风格槽固定 6 个(画风/构图/色调三元组),LLM 按主题配、失败用内置兜底
- 定妆照主体:第 1 槽产物复制进 _refs 作参考,后 5 槽走图生图
- 量产逐张容错,manifest 记录带 theme/subject/slot/master 标签
"""

from __future__ import annotations

import base64
import json
import re
import shutil
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from temu_pod import image_gen
from temu_pod.settings import ImageProvider

SLOT_COUNT = 6

# 内置兜底 6 槽(成员全部取自 image_gen 词库,保证质检/复现语义一致)
GLOBAL_SLOTS: list[dict[str, str]] = [
    {"style": image_gen.STYLE_MODIFIERS[0], "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]},
    {"style": image_gen.STYLE_MODIFIERS[1], "composition": image_gen.COMPOSITION_MODIFIERS[1], "color": image_gen.COLOR_MODIFIERS[1]},
    {"style": image_gen.STYLE_MODIFIERS[2], "composition": image_gen.COMPOSITION_MODIFIERS[2], "color": image_gen.COLOR_MODIFIERS[2]},
    {"style": image_gen.STYLE_MODIFIERS[3], "composition": image_gen.COMPOSITION_MODIFIERS[3], "color": image_gen.COLOR_MODIFIERS[3]},
    {"style": image_gen.STYLE_MODIFIERS[5], "composition": image_gen.COMPOSITION_MODIFIERS[4], "color": image_gen.COLOR_MODIFIERS[4]},
    {"style": image_gen.STYLE_MODIFIERS[8], "composition": image_gen.COMPOSITION_MODIFIERS[5], "color": image_gen.COLOR_MODIFIERS[5]},
]

_PICK_MEMBER = {
    "style": image_gen.STYLE_MODIFIERS,
    "composition": image_gen.COMPOSITION_MODIFIERS,
    "color": image_gen.COLOR_MODIFIERS,
}

# 词库的中文映射:卡片/槽位展示用,键必须和 image_gen 词库一一对应
STYLE_LABELS = {
    image_gen.STYLE_MODIFIERS[0]: "水彩",
    image_gen.STYLE_MODIFIERS[1]: "扁平矢量",
    image_gen.STYLE_MODIFIERS[2]: "手绘涂鸦",
    image_gen.STYLE_MODIFIERS[3]: "复古丝网印",
    image_gen.STYLE_MODIFIERS[4]: "温暖绘本",
    image_gen.STYLE_MODIFIERS[5]: "刺绣纹理",
    image_gen.STYLE_MODIFIERS[6]: "Riso 印刷",
    image_gen.STYLE_MODIFIERS[7]: "剪纸拼贴",
    image_gen.STYLE_MODIFIERS[8]: "木刻版画",
}

COMPOSITION_LABELS = {
    image_gen.COMPOSITION_MODIFIERS[0]: "特写留白",
    image_gen.COMPOSITION_MODIFIERS[1]: "全景叙事",
    image_gen.COMPOSITION_MODIFIERS[2]: "俯视平铺",
    image_gen.COMPOSITION_MODIFIERS[3]: "对角动势",
    image_gen.COMPOSITION_MODIFIERS[4]: "对称居中",
    image_gen.COMPOSITION_MODIFIERS[5]: "中景框景",
}

COLOR_LABELS = {
    image_gen.COLOR_MODIFIERS[0]: "酒红芥末金",
    image_gen.COLOR_MODIFIERS[1]: "青蓝月光",
    image_gen.COLOR_MODIFIERS[2]: "粉彩轻盈",
    image_gen.COLOR_MODIFIERS[3]: "红绿节日",
    image_gen.COLOR_MODIFIERS[4]: "泥土复古",
    image_gen.COLOR_MODIFIERS[5]: "糖果亮色",
}


# 默认字体库(文字款):英文进 prompt,中文做标签。地垫文字款的主流字体方向。
DEFAULT_FONTS: list[tuple[str, str]] = [
    ("bold rounded sans-serif lettering", "粗圆体"),
    ("bold vintage serif lettering", "复古衬线"),
    ("cozy hand-lettered script", "温暖手写体"),
    ("bold retro sign-painter lettering", "复古招牌字"),
    ("chalkboard hand-drawn lettering", "黑板粉笔字"),
    ("bold varsity collegiate lettering", "校队运动字"),
    ("elegant thin script lettering", "优雅细花体"),
    ("bold western slab serif lettering", "西部粗衬线"),
    ("playful chunky marker lettering", "粗马克笔"),
]


def default_pools() -> dict[str, list[tuple[str, str]]]:
    """内置默认词库(词库 2.0 + 字体库),带中文标签。"""
    return {
        "styles": [(en, STYLE_LABELS[en]) for en in image_gen.STYLE_MODIFIERS],
        "compositions": [(en, COMPOSITION_LABELS[en]) for en in image_gen.COMPOSITION_MODIFIERS],
        "colors": [(en, COLOR_LABELS[en]) for en in image_gen.COLOR_MODIFIERS],
        "fonts": list(DEFAULT_FONTS),
    }


def active_pools(config) -> dict[str, list[tuple[str, str]]]:
    """当前生效的词库:settings 里自定义了就用自定义,否则用内置默认。"""
    pools = default_pools()
    for key, terms in (
        ("styles", config.gen_styles),
        ("compositions", config.gen_compositions),
        ("colors", config.gen_colors),
        ("fonts", config.gen_fonts),
    ):
        if terms:
            pools[key] = [(t.en, t.cn or t.en) for t in terms]
    return pools


def slot_label(slot: dict[str, str], pools: dict | None = None) -> str:
    """风格槽的中文展示名,如「水彩画风 · 满铺连续 · 暖红金」。"""
    if pools is None:
        labels = {"style": STYLE_LABELS, "composition": COMPOSITION_LABELS, "color": COLOR_LABELS}
    else:
        labels = {
            "style": dict(pools["styles"]),
            "composition": dict(pools["compositions"]),
            "color": dict(pools["colors"]),
        }
    return " · ".join(
        [
            f"{labels['style'].get(slot['style'], slot['style'])}画风",
            labels["composition"].get(slot["composition"], slot["composition"]),
            labels["color"].get(slot["color"], slot["color"]),
        ]
    )


# 内置默认主题卡片:不 brainstorm 也能直接点选,或当手写参照
DEFAULT_THEME_CARDS: list[dict[str, str]] = [
    {"name": "圣诞红绿经典", "prompt": "classic red and green christmas pattern with ornaments, pine branches and ribbons", "promptCn": "经典红绿配色, ornaments/松枝/丝带"},
    {"name": "雪夜村庄", "prompt": "cozy snowy village at night with warm glowing windows and falling snowflakes", "promptCn": "雪夜村庄,暖黄灯火窗 + 落雪"},
    {"name": "复古圣诞卡车", "prompt": "red vintage truck carrying a christmas tree on a snowy forest road", "promptCn": "红色复古卡车驮圣诞树"},
    {"name": "水牛格纹", "prompt": "buffalo check plaid pattern with small festive accents like pine trees and stars", "promptCn": "水牛格纹底 + 松树星星点缀"},
    {"name": "姜饼厨房", "prompt": "gingerbread man and candy canes in a cozy christmas kitchen scene", "promptCn": "姜饼人与糖果杖的温馨厨房"},
    {"name": "北欧极简冬景", "prompt": "minimalist nordic winter scene with simple pine trees and soft geometric snow", "promptCn": "北欧极简,几何雪与简笔松树"},
]

STAGE_THEMES = "themes"
STAGE_SUBJECTS = "subjects"
STAGE_MASS = "mass"
STAGE_DONE = "done"


# ---------------------------------------------------------------------------
# run 状态文件
# ---------------------------------------------------------------------------

def runs_root(base: Path) -> Path:
    path = base / "gen_pipeline"
    path.mkdir(parents=True, exist_ok=True)
    return path


def new_run_id() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d") + "-" + uuid.uuid4().hex[:6]


def save_run(root: Path, run: dict) -> None:
    path = runs_root(root) / f"{run['runId']}.json"
    payload = json.dumps(run, ensure_ascii=False, indent=2)
    # 量产线程逐张落盘、前端同时轮询读取;直接 write_text 会把文件截断成
    # 空文件让读者撞上,所以写临时文件再原子替换。Windows 上读者开着句柄时
    # replace 会拒绝访问,多等几次;绝不退回直写(直写 = 截断窗口)。
    for attempt in range(25):
        tmp = path.with_name(f"{path.name}.{attempt % 2}.tmp")
        try:
            tmp.write_text(payload, "utf-8")
            tmp.replace(path)
            return
        except OSError:
            time.sleep(0.04 + attempt * 0.02)
    raise OSError(f"run 状态落盘失败:{path}")


def load_run(root: Path, run_id: str) -> dict:
    if not re.fullmatch(r"[\w-]+", run_id or ""):
        raise ValueError("runId 不合法")
    path = runs_root(root) / f"{run_id}.json"
    if not path.is_file():
        raise ValueError(f"找不到 run {run_id}")
    # 与写入方的原子替换之间仍可能撞上替换失败的旧文件/空读,读者端再容错重试
    last_error: Exception | None = None
    for _ in range(10):
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            last_error = exc
            time.sleep(0.08)
    raise ValueError(f"run 状态读取失败:{last_error}")


def create_run(root: Path, seed: str, auto: bool) -> dict:
    run = {
        "runId": new_run_id(),
        "seed": seed,
        "auto": auto,
        "stage": STAGE_THEMES,
        "mode": "buckets",      # buckets=按翼分配;free=自由方向/看图
        "buckets": [],          # 本次用的翼配置快照
        "allocation": {},       # 翼代号 -> 主题数
        "proposedThemes": [],   # brainstorm 出来、待确认
        "themes": [],           # 已确认(含用户手改)
        "proposedSubjects": {},  # themeId -> 待确认主体列表
        "subjects": [],         # 已确认主体
        "styleSlots": None,     # 确认主体后生成
        "massRunning": False,
        "massSummary": None,
        "defaultThemeCards": [dict(card) for card in DEFAULT_THEME_CARDS],
        "createdAt": datetime.now(timezone.utc).isoformat(),
    }
    save_run(root, run)
    return run


# ---------------------------------------------------------------------------
# Stage 1:主题 brainstorm
# ---------------------------------------------------------------------------

_THEME_PROMPT = """你是跨境电商 POD(按需印制)印花图案设计师,面向欧美市场设计地垫/化妆包图案主题。
方向:{seed}
给出 {count} 个差异化主题,要求:避开一切知名 IP/品牌/卡通形象;所有图案必须 2D 平面效果,
严禁 3D 渲染/浮雕/立体/写实光影类描述;每个主题一句话英文生图方向。
只输出 JSON 数组,每项 {{"name": 中文主题名, "prompt": 英文生图方向, "promptCn": 用中文一句话描述画面}}。
不要输出任何其他文字。"""


def _next_theme_id(run: dict) -> int:
    ids = [t["id"] for t in run["themes"]] + [t["id"] for t in run.get("proposedThemes", [])]
    return (max(ids) if ids else 0) + 1


def _next_subject_id(run: dict) -> int:
    ids = [s["id"] for s in run["subjects"]]
    return (max(ids) if ids else 0) + 1


def allocate_themes(buckets: list[dict], total: int) -> dict[str, int]:
    """按权重把 total 个主题分到各启用翼(最大余数法,权重为 0 或禁用的不参与)。

    返回 {翼代号: 数量},只含分到 >=1 个的翼。
    """
    active = [b for b in buckets if b.get("enabled", True) and int(b.get("weight") or 0) > 0]
    if not active or total < 1:
        return {}
    weight_sum = sum(int(b["weight"]) for b in active)
    quotas = []
    for bucket in active:
        raw = total * int(bucket["weight"]) / weight_sum
        quotas.append((bucket["code"], int(raw), raw - int(raw)))
    # 先 Floor,再按小数余数从大到小补到 total
    allocation = {code: count for code, count, _ in quotas if count > 0}
    remainder = total - sum(allocation.values())
    for code, _, frac in sorted(quotas, key=lambda q: -q[2]):
        if remainder <= 0:
            break
        allocation[code] = allocation.get(code, 0) + 1
        remainder -= 1
    return allocation


_BUCKET_THEME_PROMPT = """你是跨境电商 POD(按需印制)印花图案设计师,面向欧美市场设计地垫/化妆包图案。
当前内容翼:{name}(内容范围:{scope})。
为该翼设计 {count} 个差异化主题,要求:主题必须落在内容范围内;避开一切知名 IP/品牌/卡通形象;
所有图案必须 2D 平面效果,严禁 3D 渲染/浮雕/立体/写实光影类描述;每个主题一句话英文生图方向。
只输出 JSON 数组,每项 {{"name": 中文主题名, "prompt": 英文生图方向, "promptCn": 用中文一句话描述画面}}。
不要输出任何其他文字。"""


def brainstorm_bucket_themes(
    provider: ImageProvider, bucket: dict, count: int
) -> dict:
    """单个翼的主题 brainstorm:范围约束进 prompt。返回 {"themes": [...], "error": ...}。"""
    messages = [
        {
            "role": "user",
            "content": _BUCKET_THEME_PROMPT.format(
                name=bucket.get("name") or bucket.get("code"),
                scope=bucket.get("scope") or "不限",
                count=count,
            ),
        }
    ]
    last_error = "模型没有返回可用的主题列表"
    for _ in range(2):
        result = image_gen.chat_completion(provider, messages)
        if not result.ok:
            last_error = result.error
            continue
        data = image_gen.extract_json(result.content)
        themes = _normalize_themes(data)
        for theme in themes:
            theme["bucket"] = bucket.get("code", "")
            theme["bucketName"] = bucket.get("name", "")
        if themes:
            return {"themes": themes, "error": None}
        last_error = "模型输出解析不出主题 JSON"
    return {"themes": [], "error": last_error}


_THEME_REF_PROMPT = """参考上传图片的画面内容与风格,为跨境电商 POD 印花(地垫/化妆包,欧美市场)设计 {count} 个可延展的图案主题。
要求:避开一切知名 IP/品牌/卡通形象;每个主题给中文名、一句英文生图方向、一句中文画面描述。
只输出 JSON 数组,每项 {{"name": 中文主题名, "prompt": 英文生图方向, "promptCn": 中文画面描述}}。
附加方向(可忽略):{seed}"""


def brainstorm_themes(
    provider: ImageProvider, seed: str, count: int = 8, ref_b64: str | None = None
) -> dict:
    """返回 {"themes": [...], "error": None | 最后一次失败原因}。

    带 ref_b64 时变成「看图出主题」:图片随 prompt 一起给多模态模型。
    brainstorm 失败(网络/解析)不硬失败,但原因必须带出来给页面,免得
    沉默成「brainstorm 出来 0 个主题」。
    """
    if ref_b64:
        messages = [
            {
                "role": "user",
                "content": _THEME_REF_PROMPT.format(count=count, seed=seed.strip() or "无"),
            }
        ]
        images = [f"data:image/png;base64,{ref_b64}"]
    else:
        messages = [
            {
                "role": "user",
                "content": _THEME_PROMPT.format(seed=seed.strip(), count=count),
            }
        ]
        images = None
    last_error = "模型没有返回可用的主题列表"
    for _ in range(2):  # 解析失败重试一次
        result = image_gen.chat_completion(provider, messages, images=images)
        if not result.ok:
            last_error = result.error
            continue
        data = image_gen.extract_json(result.content)
        themes = _normalize_themes(data)
        if themes:
            return {"themes": themes, "error": None}
        last_error = "模型输出解析不出主题 JSON"
    return {"themes": [], "error": last_error}


def _normalize_themes(data: Any) -> list[dict[str, str]]:
    if not isinstance(data, list):
        return []
    themes = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if name and prompt:
            themes.append(
                {"name": name, "prompt": prompt, "promptCn": str(item.get("promptCn") or "").strip()}
            )
    return themes[:20]


def confirm_themes(run: dict, themes: list[dict]) -> None:
    """用户增删改/点选后的主题列表落定;清空 proposed,进入主体阶段。"""
    normalized = []
    for item in themes:
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        if name and prompt:
            normalized.append(
                {
                    "name": name,
                    "prompt": prompt,
                    "promptCn": str(item.get("promptCn") or "").strip(),
                    "bucket": str(item.get("bucket") or ""),
                    "bucketName": str(item.get("bucketName") or ""),
                }
            )
    run["themes"] = [
        {**theme, "id": index + 1} for index, theme in enumerate(normalized)
    ]
    run["proposedThemes"] = []
    run["stage"] = STAGE_SUBJECTS


# ---------------------------------------------------------------------------
# Stage 2:主体展开 + 违禁词过滤
# ---------------------------------------------------------------------------

# ---- 原型专属展开:四种产物形态,各配各的 prompt 骨架 ----

_ARCHETYPE_PROMPTS = {
    "text": """地垫主题:{name}({prompt})
设计 {count} 条英文地垫标语,要求:每条不超过 5 个单词;幽默/温馨/欢迎类;
避开知名 IP/品牌/名人;不要复杂句式。
只输出 JSON 数组,每项 {{"phrase": 英文标语原文, "name": 中文说明, "promptCn": 中文一句话}}。
不要输出其他文字。""",
    "symbol": """地垫主题:{name}({prompt})
设计 {count} 个符号款印花主体:单个大图标、粗描边、平涂色块、居中放大、一眼能认出。
避开知名 IP/品牌/卡通形象;必须 2D 平面效果。
只输出 JSON 数组,每项 {{"name": 中文主体名, "prompt": 英文主体描述(一个名词短语即可), "promptCn": 中文一句话}}。
不要输出其他文字。""",
    "allover": """地垫主题:{name}({prompt})
设计 {count} 个满铺纹样主题:每个给一组适合四方连续的纹样元素(4-6 个)。
避开知名 IP/品牌;必须 2D 平面效果。
只输出 JSON 数组,每项 {{"name": 中文纹样名, "motifs": ["英文纹样元素", ...], "promptCn": 中文一句话}}。
不要输出其他文字。""",
    "border": """地垫主题:{name}({prompt})
设计 {count} 个边框款装饰主题:主题元素的装饰边框,中间留白(可放文字或纯色)。
避开知名 IP/品牌;必须 2D 平面效果。
只输出 JSON 数组,每项 {{"name": 中文边框名, "prompt": 英文边框元素描述, "promptCn": 中文一句话}}。
不要输出其他文字。""",
}


def _normalize_archetype_subjects(archetype: str, data) -> list[dict]:
    if not isinstance(data, list):
        return []
    out = []
    for item in data:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prompt_cn = str(item.get("promptCn") or "").strip()
        if archetype == "text":
            phrase = str(item.get("phrase") or "").strip()
            if phrase and name:
                out.append({"archetype": "text", "phrase": phrase, "name": name, "promptCn": prompt_cn})
        elif archetype == "allover":
            motifs = item.get("motifs")
            motifs = [str(m).strip() for m in motifs if str(m).strip()][:8] if isinstance(motifs, list) else []
            if name and motifs:
                out.append({"archetype": "allover", "name": name, "motifs": motifs, "promptCn": prompt_cn})
        else:  # symbol / border
            prompt = str(item.get("prompt") or "").strip()
            if name and prompt:
                out.append({"archetype": archetype, "name": name, "prompt": prompt, "promptCn": prompt_cn})
    return out


def expand_subjects(
    provider: ImageProvider,
    theme: dict,
    archetype: dict,
    count: int,
    blocked_words: tuple[str, ...],
) -> dict:
    """按原型展开主体。返回 {"subjects": [...], "rejected": [...], "error": ...}。"""
    template = _ARCHETYPE_PROMPTS.get(archetype["code"])
    if template is None:
        return {"subjects": [], "rejected": [], "error": f"未知原型:{archetype['code']}"}
    messages = [
        {
            "role": "user",
            "content": template.format(name=theme["name"], prompt=theme["prompt"], count=count),
        }
    ]
    result = image_gen.chat_completion(provider, messages)
    if not result.ok:
        return {"subjects": [], "rejected": [], "error": result.error}
    items = _normalize_archetype_subjects(archetype["code"], image_gen.extract_json(result.content))
    kept, rejected = [], []
    for subject in items:
        text = " ".join(
            str(subject.get(k) or "") for k in ("name", "prompt", "phrase", "promptCn")
        ) + " ".join(subject.get("motifs") or [])
        hits = _hit_blocked(text, blocked_words)
        if hits:
            rejected.append({"name": subject["name"], "words": sorted(set(hits))})
        else:
            kept.append(subject)
    return {"subjects": kept[:10], "rejected": rejected}


_SUBJECT_PROMPT = """图案主题:{name}({prompt})
展开成 5-6 个具体印花主体(如角色/场景/纹样),要求:
避开知名 IP/品牌/卡通形象;所有主体必须 2D 平面效果,英文提示词里严禁 3D/浮雕/立体/写实渲染类词;
每个主体是一个「小故事场景」,而不是孤立角色:
- name:中文主体名
- story:英文故事梗概(1-2 句):谁 + 正在为什么而忙 + 谁在和它互动/环境怎么回应。
  必须有动作、有动机或关系,禁止静态摆拍(如 "holding a gift" 不合格,
  "racing across a log to beat the rain, while a hedgehog watches" 才合格)
- props:3-5 个服务剧情的辅助元素英文清单,必须优先从该翼内容范围取材:{scope}
- scene:故事发生的场景一句,含前景、背景各至少一个元素;背景用有色或有纹理的表面,不要纯白
- storyCn:中文一句话故事
- promptCn:中文一句话描述画面
只输出 JSON 数组,每项 {{"name":..., "story":..., "props":[...], "scene":..., "storyCn":..., "promptCn":...}}。
不要输出其他文字。"""


def _hit_blocked(text: str, blocked_words: tuple[str, ...] | list[str]) -> list[str]:
    lowered = text.lower()
    return [w for w in blocked_words if w and w.lower() in lowered]


def brainstorm_subjects(
    provider: ImageProvider, theme: dict, blocked_words: tuple[str, ...]
) -> dict:
    """返回 {"subjects": [...], "rejected": [{"name":..., "words":[...]}]}。

    chat 失败返回 {"subjects": [], "rejected": [], "error": ...}。
    """
    messages = [
        {
            "role": "user",
            "content": _SUBJECT_PROMPT.format(
                name=theme["name"], prompt=theme["prompt"], scope=theme.get("scope") or "不限",
            ),
        }
    ]
    result = image_gen.chat_completion(provider, messages)
    if not result.ok:
        return {"subjects": [], "rejected": [], "error": result.error}
    data = image_gen.extract_json(result.content)
    items = data if isinstance(data, list) else []
    kept, rejected = [], []
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        story = str(item.get("story") or "").strip()
        if not name or not (prompt or story):
            continue
        hits = _hit_blocked(name, blocked_words) + _hit_blocked(prompt, blocked_words) + _hit_blocked(story, blocked_words)
        if hits:
            rejected.append({"name": name, "words": sorted(set(hits))})
        else:
            props = item.get("props")
            kept.append(
                {
                    "name": name,
                    "prompt": prompt,
                    "story": str(item.get("story") or "").strip(),
                    "promptCn": str(item.get("promptCn") or "").strip(),
                    "storyCn": str(item.get("storyCn") or "").strip(),
                    "props": [str(pr).strip() for pr in props if str(pr).strip()][:6]
                    if isinstance(props, list)
                    else [],
                    "scene": str(item.get("scene") or "").strip(),
                }
            )
    return {"subjects": kept[:8], "rejected": rejected}


def confirm_subjects(run: dict, subjects: list[dict]) -> None:
    """落定主体(含用户增删改与每主体的定妆照开关),随后生成风格槽。"""
    normalized = []
    for item in subjects:
        name = str(item.get("name") or "").strip()
        prompt = str(item.get("prompt") or "").strip()
        # 原型主体的有效载荷各不相同:符号/边框=prompt,文字=phrase,满铺=motifs,故事=story
        has_payload = (
            prompt
            or str(item.get("story") or "").strip()
            or str(item.get("phrase") or "").strip()
            or (isinstance(item.get("motifs"), list) and any(str(m).strip() for m in item["motifs"]))
        )
        if not name or not has_payload:
            continue
        props = item.get("props")
        normalized.append(
            {
                "archetype": str(item.get("archetype") or ""),
                "phrase": str(item.get("phrase") or "").strip(),
                "motifs": [str(m).strip() for m in item.get("motifs") or [] if str(m).strip()][:8]
                if isinstance(item.get("motifs"), list)
                else [],
                "variants": int(item.get("variants") or 0),
                "crafts": [str(c) for c in item.get("crafts") or [] if str(c).strip()],
                "name": name,
                "prompt": prompt,
                "story": str(item.get("story") or "").strip(),
                "promptCn": str(item.get("promptCn") or "").strip(),
                "storyCn": str(item.get("storyCn") or "").strip(),
                "props": [str(pr).strip() for pr in props if str(pr).strip()][:6]
                if isinstance(props, list)
                else [],
                "scene": str(item.get("scene") or "").strip(),
                "themeId": int(item.get("themeId") or 0),
                "themeName": str(item.get("themeName") or ""),
                "master": bool(item.get("master")),
                "slots": {},
            }
        )
    run["subjects"] = [
        {**s, "id": index + 1} for index, s in enumerate(normalized)
    ]
    run["proposedSubjects"] = {}
    run["stage"] = STAGE_MASS


# ---------------------------------------------------------------------------
# 风格槽:LLM 按主题配,失败/不合规用内置兜底
# ---------------------------------------------------------------------------

_SLOT_PROMPT = """为主题组:{themes} 的 POD 印花图案配 {count} 个风格槽。
每个槽 = {{"style": 画风, "composition": 构图, "color": 色调}};
三个字段的值必须从下面列表里挑(不要自造):
style 候选:{styles}
composition 候选:{compositions}
color 候选:{colors}
6 个槽的画风必须互不相同;全部必须是 2D 平面画风,不要选会产生 3D/浮雕/立体效果的描述。
只输出 JSON 数组,不要其他文字。"""


def build_slots(provider: ImageProvider, run: dict, pools: dict | None = None) -> list[dict[str, str]]:
    names = "、".join(t["name"] for t in run["themes"]) or run.get("seed", "")
    messages = [
        {
            "role": "user",
            "content": _SLOT_PROMPT.format(
                themes=names,
                count=SLOT_COUNT,
                styles="; ".join(image_gen.STYLE_MODIFIERS if pools is None else [en for en, _ in pools["styles"]]),
                compositions="; ".join(image_gen.COMPOSITION_MODIFIERS if pools is None else [en for en, _ in pools["compositions"]]),
                colors="; ".join(image_gen.COLOR_MODIFIERS if pools is None else [en for en, _ in pools["colors"]]),
            ),
        }
    ]
    slots: list[dict[str, str]] | None = None
    result = image_gen.chat_completion(provider, messages)
    if result.ok:
        slots = _normalize_slots(image_gen.extract_json(result.content), pools)
    if slots is None:
        slots = [dict(slot) for slot in GLOBAL_SLOTS]
    run["styleSlots"] = slots
    return slots


def _normalize_slots(data: Any, pools: dict | None = None) -> list[dict[str, str]] | None:
    """LLM 配槽:成员必须在生效词库内、style 互不相同、恰好 6 个,否则 None 走兜底。"""
    if not isinstance(data, list) or len(data) < SLOT_COUNT:
        return None
    member = _PICK_MEMBER if pools is None else {
        "style": [en for en, _ in pools["styles"]],
        "composition": [en for en, _ in pools["compositions"]],
        "color": [en for en, _ in pools["colors"]],
    }
    seen_styles: set[str] = set()
    slots = []
    for item in data[:SLOT_COUNT]:
        if not isinstance(item, dict):
            return None
        slot = {}
        for key in ("style", "composition", "color"):
            value = str(item.get(key) or "")
            if value not in member[key]:
                return None  # 成员越库:整体判失败,兜底更稳
            slot[key] = value
        if slot["style"] in seen_styles:
            return None
        seen_styles.add(slot["style"])
        slots.append(slot)
    return slots


def variant_prompt(subject: dict, index: int, color_pool: list[tuple[str, str]] | None = None) -> str:
    """原型内第 index 个变体的 prompt(1 起)。

    文字款轮字体库;其余原型轮 archetype.crafts 工艺子集;色彩从色彩池轮转。
    """

    archetype = subject.get("archetype") or "symbol"
    crafts = subject.get("crafts") or []
    craft = crafts[(index - 1) % len(crafts)] if crafts else image_gen.STYLE_MODIFIERS[1]
    colors = [en for en, _ in (color_pool or [])] or image_gen.COLOR_MODIFIERS
    color = colors[(index - 1) % len(colors)]

    if archetype == "text":
        fonts = [en for en, _ in DEFAULT_FONTS]
        font = fonts[(index - 1) % len(fonts)]
        return (
            f'the words "{subject["phrase"]}" in {font}, '
            f"small thematic decoration, flat vector, high contrast, "
            f"text fills 60% of canvas, minimal illustration, "
            f"{image_gen.FLAT_2D_MODIFIER}, {image_gen.NO_WHITE_BG_MODIFIER}"
        )
    if archetype == "allover":
        motifs = ", ".join(subject.get("motifs") or [subject.get("prompt") or subject["name"]])
        return (
            f"seamless repeating pattern of {motifs}, medium density, even spacing, "
            f"{craft}, {color}, {image_gen.FLAT_2D_MODIFIER}, {image_gen.NO_WHITE_BG_MODIFIER}"
        )
    if archetype == "border":
        return (
            f"decorative {subject['prompt']} border frame around an empty solid-color center, "
            f"center kept clean for text, {craft}, {color}, "
            f"{image_gen.FLAT_2D_MODIFIER}, {image_gen.NO_WHITE_BG_MODIFIER}"
        )
    # symbol(默认)
    return (
        f"{subject['prompt']}, single bold icon, thick outlines, flat color blocks, "
        f"centered, subject fills 60% of canvas, no background clutter, "
        f"{craft}, {color}, {image_gen.FLAT_2D_MODIFIER}, {image_gen.NO_WHITE_BG_MODIFIER}"
    )


def slot_prompt(subject: dict, slot: dict[str, str]) -> str:
    """配方:主体(动作/表情/材质) + 道具清单 + 场景三层 + 工艺 + 镜头 + 色彩关系 + 纯2D。

    满铺/平铺类镜头下,道具清单天然成为纹样 inventory。
    """
    parts = []
    story = str(subject.get("story") or "").strip()
    if story:
        parts.append(f"story moment: {story}")
    parts.append(str(subject.get("prompt") or "").strip())
    props = [str(pr).strip() for pr in (subject.get("props") or []) if str(pr).strip()]
    if props:
        parts.append("story-relevant elements: " + ", ".join(props))
    scene = str(subject.get("scene") or "").strip()
    if scene:
        parts.append(f"scene: {scene}")
    parts += [
        slot["style"], slot["composition"], slot["color"],
        image_gen.FLAT_2D_MODIFIER, image_gen.NO_WHITE_BG_MODIFIER,
    ]
    return ", ".join(part for part in parts if part)


def normalize_slots_input(data: object, pools: dict | None = None) -> list[dict[str, str]] | None:
    """前端保存风格槽:成员必须在生效词库内,1-12 个,否则 None(拒绝)。"""
    if not isinstance(data, list) or not (1 <= len(data) <= 12):
        return None
    member = _PICK_MEMBER if pools is None else {
        "style": [en for en, _ in pools["styles"]],
        "composition": [en for en, _ in pools["compositions"]],
        "color": [en for en, _ in pools["colors"]],
    }
    out: list[dict[str, str]] = []
    for item in data:
        if not isinstance(item, dict):
            return None
        slot: dict[str, str] = {}
        for key in ("style", "composition", "color"):
            value = str(item.get(key) or "")
            if value not in member[key]:
                return None
            slot[key] = value
        out.append(slot)
    return out


def style_example_name(style: str) -> str:
    """示例图文件名:默认词库用序号,自定义画风用 x- 前缀。"""
    if style in image_gen.STYLE_MODIFIERS:
        index = image_gen.STYLE_MODIFIERS.index(style)
        return f"{index}-{image_gen.slugify(style, 'style')}.png"
    return f"x-{image_gen.slugify(style, 'style')}.png"


def font_example_name(font: str) -> str:
    return f"font-{image_gen.slugify(font, 'font')[:40]}.png"


def font_example_prompt(font: str) -> str:
    return (
        f'the word "WELCOME" in {font}, centered, high contrast, '
        f"{image_gen.FLAT_2D_MODIFIER}, background on a soft colored surface, "
        "strictly no pure white background"
    )


def style_example_prompt(style: str) -> str:
    return (
        "cute christmas gnome holding gifts, " + style +
        ", single centered motif on a colored textured background, " + image_gen.FLAT_2D_MODIFIER + ", " + image_gen.NO_WHITE_BG_MODIFIER
    )


# ---------------------------------------------------------------------------
# Stage 3:量产执行
# ---------------------------------------------------------------------------

def run_mass(
    gen_root: Path,
    provider: ImageProvider,
    run: dict,
    save: Callable[[dict], None],
    interval_s: float = image_gen.REQUEST_INTERVAL,
    generate: Callable[..., image_gen.GenerateResult] | None = None,
) -> dict:
    """逐主体逐槽量产。generate 可注入(stub 测试);默认走真实图像接口。

    断点续跑:slots 里已有 status=ok 的槽直接跳过;run["stopRequested"] 置位
    时收尾退出(取消量产),已完成的槽保留。
    """
    generate = generate or image_gen.make_generator(provider).generate
    generator = image_gen.make_generator(provider)
    out_dir = image_gen.output_dir(gen_root)
    refs_dir = gen_root / "_refs"
    slots = run.get("styleSlots") or []

    for subject in run["subjects"]:
        if run.get("stopRequested"):
            break
        slots_state = subject.setdefault("slots", {})
        # 原型主体:变体数与工艺来自主体快照;老主体:沿用全局槽位
        if subject.get("archetype"):
            subject_slots = [
                {"variant": i} for i in range(1, int(subject.get("variants") or 4) + 1)
            ]
        else:
            subject_slots = slots
        ref_b64: str | None = None
        if subject.get("master") and "1" in slots_state and slots_state["1"].get("status") == "ok":
            ref_b64 = _master_ref_b64(gen_root, run, subject)
        for index, slot in enumerate(subject_slots, 1):
            if run.get("stopRequested"):
                break
            key = str(index)
            if slots_state.get(key, {}).get("status") == "ok":
                continue  # 断点续跑:已完成的槽不重做
            if subject.get("archetype"):
                prompt = variant_prompt(subject, index)
            else:
                prompt = slot_prompt(subject, slot)
            result = generate(prompt, ref_b64) if ref_b64 and index > 1 else generate(prompt)
            record: dict[str, Any] = {
                "pipeline": run["runId"],
                "theme": subject.get("themeName", ""),
                "subject": subject["name"],
                "slot": index,
                "prompt": prompt,
                "provider": provider.name,
                "model": provider.model,
                "size": generator.size,
                "createdAt": datetime.now(timezone.utc).isoformat(),
                "attempts": result.attempts,
            }
            if not result.ok:
                record.update(status="failed", error=result.error)
                slots_state[key] = {"status": "failed", "error": result.error}
            else:
                problems = image_gen.check_image(result.png_bytes, generator.expected_size)
                if problems:
                    record.update(status="rejected", problems=problems)
                    slots_state[key] = {"status": "rejected", "problems": problems}
                else:
                    path = out_dir / image_gen.new_file_name(
                        out_dir.name, image_gen.next_index(out_dir)
                    )
                    path.write_bytes(result.png_bytes)
                    record.update(
                        status="ok",
                        file=path.name,
                        url=f"/api/gen-files/{out_dir.name}/{path.name}",
                        bytes=len(result.png_bytes),
                    )
                    slots_state[key] = {"status": "ok", "file": path.name}
                    if subject.get("master") and index == 1:
                        # 定妆照:第 1 槽产物转参考图,后 5 槽继承
                        ref_b64 = _promote_master(gen_root, refs_dir, run, subject, path)
            image_gen.append_manifest(out_dir, record)
            save(run)  # 每张落盘一次,中断不丢进度
            time.sleep(interval_s)

    total = sum(
        int(s.get("variants") or 0) or len(slots) for s in run["subjects"]
    )
    done = sum(
        1 for s in run["subjects"] for slot in s["slots"].values() if slot.get("status") == "ok"
    )
    run["massRunning"] = False
    run["stage"] = STAGE_DONE if not run.get("stopRequested") else STAGE_MASS
    run["massSummary"] = {"ok": done, "total": total}
    if run.get("stopRequested"):
        run["massError"] = "已手动停止"
    save(run)
    return run


def _promote_master(
    gen_root: Path, refs_dir: Path, run: dict, subject: dict, path: Path
) -> str:
    refs_dir.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^0-9A-Za-z]+", "-", f"{run['runId']}-s{subject['id']}").strip("-")
    ref_path = refs_dir / f"{safe[:60]}.png"
    shutil.copy2(path, ref_path)
    return base64.b64encode(ref_path.read_bytes()).decode()


def _master_ref_b64(gen_root: Path, run: dict, subject: dict) -> str | None:
    safe = re.sub(r"[^0-9A-Za-z]+", "-", f"{run['runId']}-s{subject['id']}").strip("-")
    ref_path = gen_root / "_refs" / f"{safe[:60]}.png"
    if ref_path.is_file():
        return base64.b64encode(ref_path.read_bytes()).decode()
    return None
