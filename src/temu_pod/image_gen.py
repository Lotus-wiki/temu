"""AI 文生图:provider 可插拔的图案生成 + 硬指标质检 + 产物落盘。

设计要点(2026-11 拷问结论,详见 _scratch/ai_patterns.py 验证过程):
- 整幅场景图标准:不要透明底、不抠图,模型自己画的背景就是画面的一部分
- OpenAI gpt-image-1:原生 background=transparent 参数;agnes-image-2.x:无此参数
- agnes 2.1/2.5 用档位尺寸(2K + 3:2 = 2496x1664,文档保证输出尺寸),
  2.0 用精确尺寸 1536x1024(非标档,可能被标准化)
- 质检只查硬指标:PNG / 分辨率 / 文件大小;失败跳过继续,429 等 Retry-After 重试一次
"""

from __future__ import annotations

import base64
import json
import random
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from temu_pod.settings import ImageProvider

# ---- 生成参数 ----

SIZE = "1536x1024"          # gpt-image-1 原生 3:2 档;也是 agnes 2.0 的精确尺寸
QUALITY = "medium"          # gpt-image-1 档位,约 $0.07/张
BACKGROUND = "transparent"  # 仅 OpenAI 支持;agnes 忽略
MAX_BYTES = 10 * 1024 * 1024
RATE_LIMIT_RETRIES = 1      # 429 专用重试次数
REQUEST_INTERVAL = 2.0      # 批量生成时的请求间隔(秒),守 RPM 限制

# 新命名:日期(yyyymmdd) + 4 位补零序号,如 202611230001.png;
# 老命名 NNN_slug.png 启动迁移后不再产生,但保留兼容(历史文件/quarantine 都不炸)
NEW_FILE_RE = re.compile(r"^(\d{8})(\d{4})\.png$")
LEGACY_FILE_RE = re.compile(r"^(\d{3})_")
GEN_FILE_RE = re.compile(r"^(?:\d{12}|\d{3}_[0-9A-Za-z][0-9A-Za-z-]*)\.png$")


@dataclass
class GenerateResult:
    ok: bool
    png_bytes: bytes = b""
    error: str = ""
    attempts: int = 1


def _parse_error(response: httpx.Response) -> str:
    try:
        return str(response.json().get("error", {}).get("message", response.text[:200]))
    except (ValueError, AttributeError):
        return response.text[:200]


def _post_json(url: str, api_key: str, payload: dict, timeout: float) -> GenerateResult:
    """发一次请求并把响应规整成 GenerateResult;429 在这里重试。"""
    attempts = 0
    while True:
        attempts += 1
        try:
            response = httpx.post(
                url,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            return GenerateResult(False, error=f"网络错误:{exc}", attempts=attempts)
        if response.status_code == 200:
            data = response.json()["data"][0]
            if data.get("b64_json"):
                return GenerateResult(
                    True, png_bytes=base64.b64decode(data["b64_json"]), attempts=attempts
                )
            return GenerateResult(False, error="响应里没有 b64_json", attempts=attempts)
        if response.status_code == 429 and attempts <= RATE_LIMIT_RETRIES:
            retry_after = int(response.headers.get("Retry-After", "20"))
            time.sleep(retry_after)
            continue
        # 内容审核拒绝(400)和别的错误都一样:记日志跳过,不中断批次
        return GenerateResult(
            False, error=f"HTTP {response.status_code}:{_parse_error(response)}", attempts=attempts
        )


class OpenAIGenerator:
    """gpt-image-1:OpenAI 兼容的 /images/generations 接口。

    参考图裂变走 image 参数(base64 字符串)。gpt-image-1 只有 1024x1024 /
    1536x1024 / 1024x1536 三档,没有 2K;比例只支持 1:1 / 3:2 / 2:3。
    """

    # (tier, ratio) → (gpt-image-1 size, 交付尺寸)
    _SIZES = {
        ("1K", "1:1"): ("1024x1024", (1024, 1024)),
        ("1K", "3:2"): ("1536x1024", (1536, 1024)),
        ("1K", "2:3"): ("1024x1536", (1024, 1536)),
    }

    def __init__(self, provider: ImageProvider, tier: str = "1K", ratio: str = "3:2") -> None:
        key = (tier, ratio)
        if key not in self._SIZES:
            raise ValueError(
                f"gpt-image-1 只支持 1K 档的 1:1 / 3:2 / 2:3(收到 {tier} {ratio})"
            )
        self._size, self.expected_size = self._SIZES[key]
        self.size = f"{self.expected_size[0]}x{self.expected_size[1]}"
        self.config = provider

    def generate(self, prompt: str, ref_b64: str | None = None) -> GenerateResult:
        payload: dict = {
            "model": self.config.model,
            "prompt": prompt,
            "size": self._size,
            "quality": QUALITY,
            "background": BACKGROUND,
            "n": 1,
        }
        if ref_b64:
            payload["image"] = ref_b64
        return _post_json(
            f"{self.config.base_url.rstrip('/')}/images/generations",
            self.config.api_key,
            payload,
            timeout=180.0,
        )


class AgnesGenerator:
    """agnes-image-2.x-flash:端点兼容,但没有 background/quality 参数。

    尺寸 = 档位(1K/2K)× 宽高比(文档尺寸表保证输出)。1K 的 3:2 沿用老约定:
    平台原生 1248x832,本地放大交付 1536x1024;其余比例交付平台原生尺寸。
    response_format 必须放 extra_body 内部(顶层会报错):文生图用 return_base64
    拿图,图生图(base64 输出)用 extra_body.response_format = "b64_json"。
    文档建议超时 60-360s,这里放到 300s。
    """

    RATIOS = ("1:1", "3:4", "4:3", "16:9", "9:16", "2:3", "3:2", "21:9")

    # 档位 + 比例 → 平台原生输出(文档尺寸表;2K 是 1K 的 2 倍)
    _RAW_1K = {
        "1:1": (1024, 1024), "3:4": (864, 1152), "4:3": (1152, 864),
        "16:9": (1312, 736), "9:16": (736, 1312), "2:3": (832, 1248),
        "3:2": (1248, 832), "21:9": (1568, 672),
    }
    _DELIVER_OVERRIDE = {("1K", "3:2"): (1536, 1024)}  # 老约定,不动

    def __init__(self, provider: ImageProvider, tier: str = "1K", ratio: str = "3:2") -> None:
        self.config = provider
        if self.config.model == "agnes-image-2.0-flash":
            # 2.0 没有档位参数,只认精确尺寸(1536x1024 是非标档,可能被标准化,待实测)
            self.size = "1536x1024"
            self._size_payload = {"size": "1536x1024"}
            self._raw_size = (1536, 1024)
            self.expected_size = (1536, 1024)
            return
        if tier not in ("1K", "2K") or ratio not in self.RATIOS:
            raise ValueError(f"agnes 不支持的尺寸:{tier} {ratio}")
        raw = self._RAW_1K[ratio]
        if tier == "2K":
            raw = (raw[0] * 2, raw[1] * 2)
        self._size_payload = {"size": tier, "ratio": ratio}
        self._raw_size = raw
        self.expected_size = self._DELIVER_OVERRIDE.get((tier, ratio), raw)
        self.size = f"{self.expected_size[0]}x{self.expected_size[1]}"

    def generate(self, prompt: str, ref_b64: str | None = None) -> GenerateResult:
        payload: dict = {
            "model": self.config.model,
            "prompt": prompt,
            "return_base64": True,
            **self._size_payload,
        }
        if ref_b64:
            # 图生图:image 收公网 URL 或 Data URI,本机图只能走 Data URI;
            # base64 输出必须放 extra_body.response_format(顶层会报错)
            payload["return_base64"] = False
            payload["extra_body"] = {
                "image": [f"data:image/png;base64,{ref_b64}"],
                "response_format": "b64_json",
            }
        result = _post_json(
            f"{self.config.base_url.rstrip('/')}/images/generations",
            self.config.api_key,
            payload,
            timeout=300.0,
        )
        if result.ok and result.png_bytes:
            result.png_bytes = self._to_final_size(result.png_bytes)
        return result

    def _to_final_size(self, png_bytes: bytes) -> bytes:
        """平台输出与交付尺寸不一致时本地放大;输出尺寸出乎意料就原样交回质检拦。"""
        if self._raw_size == self.expected_size:
            return png_bytes
        image = Image.open(BytesIO(png_bytes))
        if image.size == self.expected_size:
            return png_bytes
        if image.size != self._raw_size:
            return png_bytes  # 不是平台承诺的档位尺寸,别乱缩放,让质检报出来
        image = image.resize(self.expected_size, Image.LANCZOS)
        out = BytesIO()
        image.save(out, "PNG")
        return out.getvalue()


def make_generator(
    provider: ImageProvider, tier: str = "1K", ratio: str = "3:2"
):
    """按名字/域名挑 generator;都不像就当 OpenAI 兼容处理。tier: 1K/2K;ratio: 见 AgnesGenerator.RATIOS。"""
    marker = f"{provider.name} {provider.base_url}".lower()
    if "agnes" in marker:
        return AgnesGenerator(provider, tier, ratio)
    return OpenAIGenerator(provider, tier, ratio)


# ---------------------------------------------------------------------------
# 提示词变体注入:同一 prompt 批量生成时,模型总是收敛到最常见构图(agnes 没有
# seed/temperature 可调),差异化只能在提示词层面造。每张从三个词库各抽一个
# 修饰词,同批 N 张天然岔开;manifest 记录最终发送的 prompt,可复现。
# ---------------------------------------------------------------------------

# 词库 2.0(2026-11-30 A/B 实验定型):风格 = 工艺描述(不是 genre 标签),
# 构图 = 镜头语言(视觉差异远大于画风),色调 = 具体色彩关系(不是口号)。
# 改动依据:_ab_compare 实验证明工艺+镜头是「死板」的最大杠杆。
STYLE_MODIFIERS = [
    "transparent watercolor, wet-on-wet bleeding edges, visible paper texture, soft layered washes",
    "clean geometric flat vector, crisp edges, subtle paper grain",
    "hand-drawn doodle, wobbly ink outlines, visible pen strokes, sketchbook feel",
    "vintage screen print, halftone dot shading, limited 3-color registration, retro poster texture",
    "soft storybook gouache, gentle matte colors, rounded cozy shapes, picture-book charm",
    "visible running stitch embroidery, thread color variation, linen base fabric texture",
    "risograph print, grainy ink texture, overprinted color layers, slight misregistration",
    "paper cut-out collage, layered paper edges, soft shadows between paper layers",
    "bold black linocut, carved wood grain texture, hand-printed ink with slight imperfections",
]

COMPOSITION_MODIFIERS = [
    "close-up framing, main subject in the left third, generous negative space",
    "wide full-body scene with low horizon and big sky",
    "top-down flat lay composition inside a decorative border",
    "diagonal dynamic composition with a clear focal path",
    "symmetrical central composition, subject front and center",
    "medium shot with subject framed by foreground elements",
]

COLOR_MODIFIERS = [
    "wine red and mustard gold on cream base, gold as accent",
    "deep teal and warm silver-grey, moonlit cool harmony",
    "soft pastel pink, mint and cream, airy and gentle",
    "high contrast festive red and green with black outline accents",
    "muted terracotta, olive and oatmeal, earthy vintage",
    "candy bright primary colors, playful and saturated",
]

# 模型对「铺满画布」的理解常不到位:直接说 full bleed / edge to edge 比
# 「pattern」「seamless」这类间接词管用
FULL_BLEED_MODIFIER = (
    "seamless pattern that fills the entire canvas edge to edge, "
    "full bleed, no empty background, no border margin"
)

# 硬约束(2026-11-25 定):所有产出必须 2D 平面,严禁 3D/浮雕/立体效果。
# 凡是最终发给图像模型的 prompt 都必须带上它:slot_prompt / vary_prompt /
# 服务端单发与示例图。不放 generator 里是为了让 manifest 记录的就是实际发送版。
FLAT_2D_MODIFIER = (
    "flat 2D illustration, strictly no 3D render, no embossing, "
    "no relief effect, no realistic depth, no drop shadow"
)

# 硬约束(2026-11-30 定):避免纯白底色 —— 白底图在地垫/化妆包模板里会露底,
# 场景图也不该出现。与 FLAT_2D_MODIFIER 成对出现在所有 prompt 出口。
NO_WHITE_BG_MODIFIER = (
    "background on a soft colored or textured surface, "
    "strictly no pure white background, no plain white backdrop"
)


def vary_prompt(
    prompt: str,
    full_bleed: bool = False,
    rng: random.Random | None = None,
    style: str | None = None,
    pools: dict | None = None,
) -> str:
    """给 prompt 注入风格/构图/色调修饰词,让同批生成的图差异化。

    style 指定时固定画风(构图/色调仍随机),用于生成页的「风格点选」。
    pools 是生效词库({"styles"/"compositions"/"colors": [(en, cn)...]}),
    默认用内置词库。
    """
    chooser = rng or random
    styles = [en for en, _ in pools["styles"]] if pools else STYLE_MODIFIERS
    compositions = [en for en, _ in pools["compositions"]] if pools else COMPOSITION_MODIFIERS
    colors = [en for en, _ in pools["colors"]] if pools else COLOR_MODIFIERS
    parts = [
        prompt.strip(),
        style if style is not None else chooser.choice(styles),
        chooser.choice(compositions),
        chooser.choice(colors),
    ]
    if full_bleed:
        parts.append(FULL_BLEED_MODIFIER)
    parts.append(FLAT_2D_MODIFIER)
    parts.append(NO_WHITE_BG_MODIFIER)
    return ", ".join(part for part in parts if part)


# ---------------------------------------------------------------------------
# 文本模型(chat/completions):流水线 brainstorm 用,与图像同一个 provider/key。
# 不依赖 response_format 参数(各家支持参差),让模型「只输出 JSON」后从
# 回复里抠 JSON 块,兼容性最好。
# ---------------------------------------------------------------------------


@dataclass
class ChatResult:
    ok: bool
    content: str = ""
    error: str = ""


def chat_completion(
    provider: ImageProvider,
    messages: list[dict],
    timeout: float = 60.0,
    images: list[str] | None = None,
) -> ChatResult:
    """images: Data URI 列表(OpenAI 多模态格式),放在最后一条 user 消息里。

    agnes-3.0 是多模态;不支持的 relay 会在调用时报错,上层按 brainstorm
    失败透出原因。
    """
    payload_messages = [dict(m) for m in messages]
    if images:
        last = payload_messages[-1]
        content: list[dict] = [{"type": "text", "text": str(last.get("content") or "")}]
        content.extend(
            {"type": "image_url", "image_url": {"url": uri}} for uri in images
        )
        last["content"] = content
    payload = {
        "model": provider.effective_chat_model,
        "messages": payload_messages,
        "temperature": 0.9,
    }
    attempts = 0
    while True:
        attempts += 1
        try:
            response = httpx.post(
                f"{provider.base_url.rstrip('/')}/chat/completions",
                headers={
                    "Authorization": f"Bearer {provider.api_key}",
                    "Content-Type": "application/json",
                },
                json=payload,
                timeout=timeout,
            )
        except httpx.HTTPError as exc:
            return ChatResult(False, error=f"网络错误:{exc}")
        if response.status_code == 200:
            try:
                content = response.json()["choices"][0]["message"]["content"]
            except (ValueError, KeyError, IndexError, TypeError):
                return ChatResult(False, error="chat 响应结构不合法")
            return ChatResult(True, content=str(content))
        if response.status_code == 429 and attempts <= RATE_LIMIT_RETRIES:
            retry_after = int(response.headers.get("Retry-After", "10"))
            time.sleep(retry_after)
            continue
        return ChatResult(
            False, error=f"HTTP {response.status_code}:{_parse_error(response)}"
        )


def extract_json(content: str):
    """从模型回复里抠第一个 JSON 数组/对象;抠不到返回 None。

    模型常在 JSON 外面裹废话(「好的,这是结果:」),直接 json.loads 会炸。
    """
    if not isinstance(content, str) or not content.strip():
        return None
    text = content.strip()
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except ValueError:
                continue
    return None


# ---------------------------------------------------------------------------
# 质检与落盘
# ---------------------------------------------------------------------------


def check_image(png_bytes: bytes, expected_size: tuple[int, int]) -> list[str]:
    """硬指标:PNG / 分辨率 / 大小。整幅场景图标准是满幅画面(可以是 RGB 全底,
    也可以是带不透明 alpha 的 RGBA),有透明通道时只拦「几乎全透明」的废片。"""
    problems: list[str] = []
    if len(png_bytes) > MAX_BYTES:
        problems.append(f"文件过大:{len(png_bytes) / 1024 / 1024:.1f}MB")
    try:
        image = Image.open(BytesIO(png_bytes))
    except Exception as exc:  # PIL 抛的错类型很杂,这里图省事
        return problems + [f"不是有效图片:{exc}"]
    if image.format != "PNG":
        problems.append(f"格式是 {image.format},不是 PNG")
    if image.size != expected_size:
        problems.append(f"分辨率 {image.size},不是 {expected_size}")
    if image.mode == "RGBA":
        alpha = np.asarray(image.getchannel("A"))
        ratio = int((alpha < 16).sum()) / float(image.width * image.height)
        if ratio > 0.95:
            problems.append(f"透明像素占比 {ratio:.1%},几乎全透明")
    return problems


def slugify(topic: str, fallback: str) -> str:
    slug = re.sub(r"[^0-9A-Za-z]+", "-", topic).strip("-").lower()
    return (slug or fallback)[:40]


def output_dir(root: Path, when: datetime | None = None) -> Path:
    day = (when or datetime.now(timezone.utc)).strftime("%Y%m%d")
    path = root / day
    path.mkdir(parents=True, exist_ok=True)
    return path


def next_index(out_dir: Path) -> int:
    """按目录里已有的最大编号 +1,别用清单长度:多次跑会互相覆盖。

    新老两种命名都要认:202611230001.png 取后 4 位,001_old.png 取前 3 位。
    """
    highest = 0
    for existing in out_dir.glob("*.png"):
        new = NEW_FILE_RE.match(existing.name)
        if new:
            highest = max(highest, int(new.group(2)))
            continue
        legacy = LEGACY_FILE_RE.match(existing.name)
        if legacy:
            highest = max(highest, int(legacy.group(1)))
    return highest + 1


def new_file_name(date: str, index: int) -> str:
    """图库文件名:日期 + 4 位补零序号,如 202611230001.png。"""
    return f"{date}{index:04d}.png"


def migrate_legacy_names(root: Path) -> list[tuple[str, str]]:
    """把老命名 NNN_slug.png 迁成 yyyymmddNNNN.png(序号沿用旧前缀,顺序不乱)。

    幂等:已是新命名的跳过;目标名被占(理论上不该发生)就顺延空位。
    顺手把 manifest.json 里的 file/quarantine 字段改成新名。
    """
    renames: list[tuple[str, str]] = []
    if not root.is_dir():
        return renames
    mapping: dict[str, str] = {}
    for day_dir in sorted(root.iterdir()):
        if not (day_dir.is_dir() and re.fullmatch(r"\d{8}", day_dir.name)):
            continue
        date = day_dir.name
        used = {p.name for p in day_dir.glob("*.png")}
        for path in sorted(day_dir.glob("*.png")):
            legacy = LEGACY_FILE_RE.match(path.name)
            if not legacy:
                continue
            index = int(legacy.group(1))
            target = new_file_name(date, index)
            while target in used:  # 撞名就顺延,绝不覆盖
                index += 1
                target = new_file_name(date, index)
            path.rename(day_dir / target)
            used.add(target)
            renames.append((path.name, target))
            mapping[path.name] = target

    if mapping:
        manifest_path = root / "manifest.json"  # 旧版把清单放在根目录的也兼容
        candidates = [manifest_path] + [
            d / "manifest.json" for d in root.iterdir() if d.is_dir()
        ]
        for candidate in candidates:
            if not candidate.is_file():
                continue
            try:
                rows = json.loads(candidate.read_text("utf-8"))
            except (OSError, ValueError):
                continue
            changed = False
            for row in rows if isinstance(rows, list) else []:
                if not isinstance(row, dict):
                    continue
                for key in ("file", "quarantine"):
                    if row.get(key) in mapping:
                        row[key] = mapping[row[key]]
                        changed = True
            if changed:
                candidate.write_text(
                    json.dumps(rows, ensure_ascii=False, indent=2), "utf-8"
                )
    return renames


def append_manifest(out_dir: Path, record: dict) -> None:
    manifest_path = out_dir / "manifest.json"
    manifest = (
        json.loads(manifest_path.read_text("utf-8")) if manifest_path.exists() else []
    )
    manifest.append(record)
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), "utf-8")


# 归档目录:冷存储,图库列表/迁移/网页服务都不碰它
ARCHIVE_DIR = "_archive"


def list_files(root: Path) -> list[dict]:
    """递归列出产物(新日期在前、同日期编号大的在前),带尺寸方便前端排版。

    只认 yyyymmdd 日期目录;_archive 和 _refs 不在图库里出现。
    manifest 里有标签记录(pipeline/theme/subject/slot)的,按文件名合并到文件上。
    """
    files: list[dict] = []
    if not root.is_dir():
        return files
    for day_dir in sorted(root.iterdir()):
        if not (day_dir.is_dir() and re.fullmatch(r"\d{8}", day_dir.name)):
            continue
        tags_by_file: dict[str, dict] = {}
        manifest_path = day_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                rows = json.loads(manifest_path.read_text("utf-8"))
            except (OSError, ValueError):
                rows = []
            for row in rows if isinstance(rows, list) else []:
                if isinstance(row, dict) and row.get("file"):
                    tags_by_file.setdefault(
                        str(row["file"]),
                        {
                            key: row.get(key)
                            for key in ("pipeline", "theme", "subject", "slot")
                            if row.get(key) is not None
                        },
                    )
        for path in sorted(day_dir.glob("*.png")):
            record = {
                "date": day_dir.name,
                "name": path.name,
                "url": f"/api/gen-files/{day_dir.name}/{path.name}",
                "bytes": path.stat().st_size,
            }
            record.update(tags_by_file.get(path.name, {}))
            try:
                with Image.open(path) as image:
                    record["width"], record["height"] = image.size
            except Exception:
                pass
            files.append(record)
    files.sort(key=lambda item: (item["date"], item["name"]), reverse=True)
    return files


def archive_days(root: Path, keep_today: bool = True) -> list[str]:
    """把日期目录整体挪进 _archive/(当天默认保留),返回挪走的目录名。

    幂等:再跑一遍没有可挪的就返回空。_archive 里已有同名目录时按文件合并。
    """
    moved: list[str] = []
    if not root.is_dir():
        return moved
    today = datetime.now(timezone.utc).strftime("%Y%m%d")
    archive_root = root / ARCHIVE_DIR
    for day_dir in sorted(root.iterdir()):
        if not day_dir.is_dir() or not re.fullmatch(r"\d{8}", day_dir.name):
            continue
        if keep_today and day_dir.name == today:
            continue
        archive_root.mkdir(exist_ok=True)
        shutil.move(str(day_dir), str(archive_root / day_dir.name))
        moved.append(day_dir.name)
    return moved
