"""场景图 → 切片资产(平台自建模板要的那 5 张 PNG)。

平台渲染只认切片资产 + 切片 JSON,PSD 只是存档。所以这里不碰 PSD,专注把
「1 张场景图」拆成:背景 / 底层 / 蒙版 / 顶层阴影 / 预览。真实样本(公开 OSS,
`v2/mockup/template-parse-json/...`)的结构:
- `layer_01_001` 整张场景,alpha 全 255;
- `layer_01_002` 白底,alpha = 地毯区域;
- `mask_01_01` 白底 + 同一份 alpha(真实样本里 rgb 恒为 255);
- `layer_01_003` 深灰贴边内阴影,alpha 上限 64;
- `preview_01` 图案铺进地毯后的成品图,alpha 全 255。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np

from PIL import Image, ImageFilter

from temu_pod.config import TEMPLATE_SLICE_SIZE
from temu_pod.imaging import (
    ImageQualityError,
    distance_to_background,
    expand_rug_mask,
    find_rug_quad,
)

# 顶层压边的 alpha 上限:真实样本最外圈 alpha 就是 64
EDGE_SHADOW_MAX_ALPHA = 64

# 压边的**分圈结构**。实测真实样本的 alpha 直方图不是连续渐变,而是几层明显
# 尖峰:4 / 12 / 24 / 41 / 64,各约 1300 像素(最外圈 3168)。也就是压边由
# 5 圈同心实线叠成,模拟地毯编织的层叠厚度——这正是"压边感"的来源。
# 用连续线性渐变做不出来,那样只会糊成一片灰晕。
#
# 每项 = (离边缘的距离 / 压边总宽, alpha)。位置归一化后与切片尺度无关。
EDGE_SHADOW_BANDS = (
    (0.00, 64),  # 最外圈:紧贴地毯边缘,满强度
    (0.35, 41),
    (0.58, 24),
    (0.76, 12),
    (0.90, 4),  # 最内圈:最淡,平缓渗进毯面
)

# 压边总宽(占切片边长的比例)。实测样本从边缘到最内圈淡出约 20px(800 画布),
# 20/800 = 0.025。只在**没有滚边**的场景用(有滚边时滚边本身已提供立体感,
# 不再叠阴影层),所以保持真实样本的宽度,让 5 圈完整落位。
EDGE_SHADOW_RATIO = 0.025

# 阴影底色:真实样本是深灰到黑,取个接近的深灰
_EDGE_SHADOW_RGB = (36, 36, 36)

# 没有图案时预览用的占位色:一眼能看出是占位而不是真实效果
_PLACEHOLDER_RGB = (110, 140, 170)

# 图案四周补的边(占切片边长的比例):防双三次采样越界取到黑边。
# 补多少和四边形的透视强度有关——强透视下,四边形角上的像素反查到源图时
# 会偏离图案边缘很远(实测约 10% 边长),补几个像素根本不够,毯面边上会留黑边。
_PATTERN_PAD_RATIO = 0.1


@dataclass(frozen=True)
class SliceAsset:
    """一张待上传的切片资产。`kind` 对应平台切片 JSON 的 assets[].kind。"""

    field_name: str
    kind: str
    image: Image.Image
    filename: str = ""

    def __post_init__(self) -> None:
        if not self.filename:
            object.__setattr__(self, "filename", f"{self.field_name}.png")


def build_slice(
    scene: Image.Image | np.ndarray,
    mask: np.ndarray,
    quad: Sequence[tuple[int, int]],
    size: int = TEMPLATE_SLICE_SIZE,
    pattern: Image.Image | np.ndarray | None = None,
    border_width: int | None = None,
) -> list[SliceAsset]:
    """把一张场景图和它的地毯掩码/四角,合成平台切片要的全部资产。

    `quad` 用场景图原图像素坐标,这里统一缩放到 `size` 见方;返回顺序与真实样本的
    assets[] 一致(预览、背景、底层、蒙版、顶层)。

    `border_width` 是地毯包边(滚边)的宽度,用场景图原图像素。给了就把地毯
    轮廓向外扩这么多(把滚边外侧的暗槽并进产品),图案铺满整张地毯,滚边的
    受光起伏转成阴影层叠在图案上,保住立体感。不给则按白掩码当轮廓。
    """
    source = _as_rgb_image(scene)
    source_mask = _as_mask(mask, source.size)
    quad = list(quad)
    # 纯白掩码止于滚边高光,暗槽在地毯外面。滚边是产品自己的立体侧面,必须
    # 并进轮廓,否则成品比照片里的地毯小一圈,四周贴不齐。
    if border_width:
        source_mask = expand_rug_mask(source_mask, border_width)
        # 四角得跟着新轮廓重算:透视四边形还是旧的小轮廓,扩出来的那一圈
        # 就落在四边形外面,铺不上图案(预览里会是一圈黑边)。
        quad = find_rug_quad(source_mask)
    corners = _scaled_quad(quad, source.size, size)
    _reject_degenerate_quad(corners)

    background = source.resize((size, size), Image.LANCZOS).convert("RGBA")
    rug_alpha = _resize_mask(source_mask, (size, size))

    base = _white_with_alpha(rug_alpha)
    # 图案铺满整张地毯(含滚边),滚边的立体感改由阴影层提供
    mask_image = _white_with_alpha(rug_alpha)
    preview = _render_preview(background, rug_alpha, corners, pattern, size)
    # 阴影按"叠完之后等于原图那圈的明暗"反算 alpha,预览与照片的立体感一致
    edge = _edge_shadow(
        rug_alpha,
        size,
        rim_lightness=_scaled_rim(source, source_mask, border_width, size),
        pattern_luminance=_pattern_luminance(preview),
    )
    preview = _overlay_edge(preview, edge)

    return [
        SliceAsset("preview_01", "preview", preview),
        SliceAsset("layer_01_001", "layer", background),
        SliceAsset("layer_01_002", "layer", base),
        SliceAsset("mask_01_01", "mask", mask_image),
        SliceAsset("layer_01_003", "layer", edge),
    ]


def _as_rgb_image(scene: Image.Image | np.ndarray) -> Image.Image:
    image = scene if isinstance(scene, Image.Image) else Image.fromarray(np.asarray(scene))
    return image.convert("RGB")


def _as_mask(mask: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """掩码统一成 bool;尺寸与场景图不一致时直接报错,不猜。"""
    array = np.asarray(mask)
    if array.ndim != 2:
        raise ImageQualityError("掩码必须是二维的灰度/布尔数组")
    height, width = size[1], size[0]
    if array.shape != (height, width):
        raise ImageQualityError(
            f"掩码尺寸 {array.shape[1]}x{array.shape[0]} 与场景图 {width}x{height} 对不上"
        )
    return array.astype(bool)


def _resize_mask(mask: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """放大/缩小掩码用最近邻,保持硬边;抗锯齿会在地毯边缘造出半透明脏边。"""
    image = Image.fromarray((mask.astype(np.uint8) * 255), mode="L")
    if image.size != size:
        image = image.resize(size, Image.NEAREST)
    return np.asarray(image) > 127


def _scaled_quad(
    quad: Sequence[tuple[int, int]],
    source_size: tuple[int, int],
    size: int,
) -> list[tuple[float, float]]:
    """四角从原图坐标换算到切片坐标。"""
    if len(quad) != 4:
        raise ImageQualityError("地毯四角必须是 4 个点")
    scale_x = size / float(source_size[0])
    scale_y = size / float(source_size[1])
    return [(float(x) * scale_x, float(y) * scale_y) for x, y in quad]


def _reject_degenerate_quad(quad: Iterable[tuple[float, float]]) -> None:
    """四点共线/重合时透视变换是奇异的,算出来会是一张糊图。"""
    points = np.asarray(list(quad), dtype=np.float64)
    if not np.isfinite(points).all():
        raise ImageQualityError("地毯四角坐标不合法")
    # 多边形面积(鞋带公式);绝对值太接近 0 就是退化了
    x, y = points[:, 0], points[:, 1]
    area = 0.5 * abs(float(np.dot(x, np.roll(y, -1)) - np.dot(y, np.roll(x, -1))))
    if area < 1.0:
        raise ImageQualityError("地毯四角挤成一条线了,没法做透视变换;换一张能看清地毯四角的场景图")


def _white_with_alpha(alpha: np.ndarray) -> Image.Image:
    """纯白 RGB + 掩码 alpha,对应样本里的 layer_01_002 / mask_01_01。"""
    height, width = alpha.shape
    array = np.zeros((height, width, 4), dtype=np.uint8)
    array[:, :, :3] = 255
    array[:, :, 3] = np.where(alpha, 255, 0).astype(np.uint8)
    return Image.fromarray(array, mode="RGBA")


def _edge_shadow(
    alpha: np.ndarray,
    size: int,
    rim_lightness: np.ndarray | None = None,
    pattern_luminance: np.ndarray | None = None,
) -> Image.Image:
    """贴边压边:贴地毯边缘叠几圈同心实线,alpha 按 `EDGE_SHADOW_BANDS` 分档。

    真实样本(`layer_01_003`)的 alpha 直方图是几个尖峰(4/12/24/41/64),不是
    连续渐变——压边由若干圈线叠成,模拟编织地毯的层叠厚度。所以这里按**到边缘
    的像素距离**分档着色:第 k 次腐蚀剩下的像素,就是离边缘至少 k 像素的区域。

    `rim_lightness` / `pattern_luminance` 是"有滚边"路径要用的两张图,与
    `size×size` 切片同尺寸:
    - `rim_lightness`:滚边那一圈相对毯面的**明暗倍率**(0..1,其余位置 1.0);
    - `pattern_luminance`:铺好图案后该处的亮度(0..255)。
    给了这两个就不再用上面的分档,而是按"叠完之后亮度 = 255 × 倍率"反算
    alpha:`a = 255·(P − 255·ratio)/(P − 36)`,P 是图案亮度、36 是阴影底色。
    目标按**白色**算(滚边和毯面同是白料),所以对饱和的图案色只做适度压暗,
    不会把彩色图案压成一条脏黑边。

    压边**只在地毯内侧**:毯外 alpha 恒为 0,否则会在场景上糊一圈脏边。
    """
    if rim_lightness is not None:
        ratio = np.asarray(rim_lightness, dtype=np.float32)
        source = np.asarray(pattern_luminance, dtype=np.float32)
        # 滚边色是**白**的(和毯面同料),所以目标亮度要相对"白"来算:
        #   L = 255·ratio
        # 直接拿图案亮度乘倍率,饱和色会被压成脏深色,滚边变成一条突兀的黑边。
        # 按白色算出来的目标更高,图案在该处只被适度压暗,读起来仍是"一条白边
        # 的暗槽",与照片观感一致。
        target = 255.0 * ratio
        floor = float(_EDGE_SHADOW_RGB[0])
        # 合成公式 a = 255·(P − L)/(P − 36);P 低于目标时说明图案本身比滚边暗,
        # 不再压(alpha 为 0),否则会把深色图案压成纯黑。
        span = np.maximum(source - floor, 1.0)
        alpha_map = np.clip((source - target) * 255.0 / span, 0.0, 255.0)
        alpha_map = np.where(alpha, alpha_map, 0.0)
        height, width_px = alpha.shape
        array = np.zeros((height, width_px, 4), dtype=np.uint8)
        array[:, :, :3] = _EDGE_SHADOW_RGB
        array[:, :, 3] = alpha_map.round().astype(np.uint8)
        return Image.fromarray(array, mode="RGBA")

    width = max(1, int(round(size * EDGE_SHADOW_RATIO)))

    # depth[p] = 像素离地毯边缘的层数(边缘本身为 1);毯外为 0
    depth = alpha.astype(np.int16)
    current = alpha
    for k in range(2, width + 1):
        eroded = (
            np.asarray(
                Image.fromarray(current.astype(np.uint8) * 255, mode="L").filter(
                    ImageFilter.MinFilter(3)
                )
            )
            > 127
        )
        if not eroded.any():
            break
        depth = np.where(eroded, k, depth)
        current = eroded

    # 按归一化深度查分圈表的 alpha。用**阶跃**而不是插值:样本是几圈明显的
    # 实线,插值会把它们摊成连续渐变,又糊回一片灰晕。
    positions = np.array([band[0] for band in EDGE_SHADOW_BANDS], dtype=np.float32)
    alphas = np.array([band[1] for band in EDGE_SHADOW_BANDS], dtype=np.float32)
    normalized = (depth.astype(np.float32) - 1.0) / width
    # searchsorted 找"不大于当前深度的最后一个档位",超出最内圈则淡出为 0
    index = np.searchsorted(positions, normalized, side="right") - 1
    # `current` 是腐蚀 width 次后仍然存活的像素,也就是离边缘超过整条压边宽度的
    # 毯心。它们必须彻底无阴影——否则这些 depth 恰好等于 width 的像素会落进
    # 最内一档,整块毯面被染上一层洗不掉的淡灰。
    inside = (index >= 0) & (normalized <= positions[-1]) & ~current
    scaled = np.where(inside, alphas[np.maximum(index, 0)], 0.0)
    scaled = np.where(alpha, scaled, 0.0)
    scaled = np.clip(scaled, 0, EDGE_SHADOW_MAX_ALPHA).round()
    height, width_px = alpha.shape
    array = np.zeros((height, width_px, 4), dtype=np.uint8)
    array[:, :, :3] = _EDGE_SHADOW_RGB
    array[:, :, 3] = scaled.astype(np.uint8)
    return Image.fromarray(array, mode="RGBA")


def _scaled_rim(
    scene: Image.Image | np.ndarray,
    mask: np.ndarray,
    border_width: int | None,
    size: int,
) -> np.ndarray | None:
    """把滚边那一圈的相对明暗倍率缩放到切片尺寸;没有滚边返回 None。"""
    lightness = _rim_lightness(scene, mask, border_width)
    if lightness is None:
        return None
    # 0..1 的倍率映射到 0..255 再走图像缩放,保持亚像素精度
    image = Image.fromarray((lightness.clip(0, 1) * 255).round().astype(np.uint8), mode="L")
    if image.size != (size, size):
        image = image.resize((size, size), Image.LANCZOS)
    return np.asarray(image, dtype=np.float32) / 255.0


def _pattern_luminance(preview: Image.Image) -> np.ndarray:
    """铺好图案后的亮度图,用来按"叠完要等于图案亮度×倍率"反算阴影 alpha。"""
    return np.asarray(preview.convert("RGB"), dtype=np.float32).mean(axis=2)


def _overlay_edge(preview: Image.Image, edge: Image.Image) -> Image.Image:
    """把阴影层 alpha 合成到预览上(平台用 normal 模式叠 `layer_01_003`)。"""
    return Image.alpha_composite(preview.convert("RGBA"), edge).convert("RGBA")


def _rim_lightness(
    scene: Image.Image | np.ndarray, mask: np.ndarray, border_width: int | None
) -> np.ndarray | None:
    """量出滚边那一圈的**相对明暗倍率**(0..1,原图尺寸),毯面为 1.0。

    图案铺满滚边后,滚边原本的受光结构被盖掉了,必须压回去,否则滚边变成
    一条死平的色带。

    **必须用相对倍率,不能用绝对亮度**:原场景是白毯,滚边也是白的(高光
    250、暗槽 57);图案却是米黄的(约 207)。照搬绝对亮度会把米黄压到 57,
    出来一条突兀的黑边。取"相对毯面暗多少"再乘到图案上,换什么颜色的图案
    都保持同一条立体边。

    滚边圈以外返回 1.0(不压暗);没有滚边返回 None。
    """
    if not border_width or border_width <= 0:
        return None
    if isinstance(scene, Image.Image):
        scene = np.asarray(scene.convert("RGB"), dtype=np.uint8)
    luminance = scene.astype(np.float32).mean(axis=2)
    # 毯面基准:掩码内亮度的 75 分位(避开织纹暗点和高光)
    base = float(np.percentile(luminance[mask], 75))
    if base <= 0:
        return None
    ratio = np.clip(luminance / base, 0.0, 1.0)
    # 滚边 = 地毯内侧一圈:每个地毯像素到最近背景像素的距离不超过 border_width。
    # 注意是对 `mask` 求距离、用 `mask` 圈定**内侧**——反过来会在整片地板和
    # 墙面上都圈出一圈,把场景本身也压暗。
    rim = mask & (distance_to_background(mask) <= border_width)
    return np.where(rim, ratio, 1.0)


def _render_preview(
    background: Image.Image,
    paste_alpha: np.ndarray,
    quad: Sequence[tuple[float, float]],
    pattern: Image.Image | np.ndarray | None,
    size: int,
) -> Image.Image:
    """预览图 = 背景 + 图案铺进地毯。整张不透明,用于人工核对模板效果。

    `paste_alpha` 是图案**实际铺到的范围**;预览必须和平台用同一份蒙版,否则
    本地看着对、平台出来图案位置不对。阴影层由调用方在这之后叠加。
    """
    if pattern is None:
        pattern_layer = Image.new("RGB", (size, size), _PLACEHOLDER_RGB)
    else:
        pattern_image = (
            pattern if isinstance(pattern, Image.Image) else Image.fromarray(np.asarray(pattern))
        ).convert("RGB")
        # 图案先拉满整张切片,再用透视变换压到地毯四角上
        pattern_layer = pattern_image.resize((size, size), Image.LANCZOS)

    # 四边形边界正好压在图案边缘,双三次采样会越界取到 Pillow 的黑色填充,
    # 在地毯边上留下一圈黑边。四周按比例补边,采样就始终有值。
    pad = _pattern_pad(size)
    padded = np.pad(
        np.asarray(pattern_layer), ((pad, pad), (pad, pad), (0, 0)), mode="edge"
    )
    warped = _perspective_into_quad(Image.fromarray(padded), quad, size)
    preview = background.copy()
    # 蒙版必须与平台用的 `mask_01_01` 完全一致(硬边):平台靠它做裁剪,羽化
    # 会变成半透明边;预览若自作主张羽化,本地和平台就会是两个样子。
    preview.paste(
        warped, (0, 0), Image.fromarray((paste_alpha * 255).astype(np.uint8), mode="L")
    )
    return preview.convert("RGBA")


def _pattern_pad(size: int) -> int:
    """图案补边像素数,按切片边长的固定比例。"""
    return max(8, int(round(size * _PATTERN_PAD_RATIO)))


def _perspective_into_quad(
    image: Image.Image,
    quad: Sequence[tuple[float, float]],
    size: int,
) -> Image.Image:
    """把整张图按透视变换铺到四边形里。

    Pillow 的 `Image.transform(..., PERSPECTIVE, coeffs)` 是"从目标反查源"的逆变换,
    所以这里解的是 `quad → 整张图` 的单应矩阵。图四周有 `_pattern_pad(size)` 的补边,
    整张图的有效区域从 (pad, pad) 开始。
    """
    pad = _pattern_pad(size)
    source = [
        (float(pad), float(pad)),
        (float(pad + size), float(pad)),
        (float(pad + size), float(pad + size)),
        (float(pad), float(pad + size)),
    ]
    coeffs = _perspective_coefficients(source, list(quad))
    return image.transform((size, size), Image.PERSPECTIVE, coeffs, Image.BICUBIC)


def _perspective_coefficients(
    source: Sequence[tuple[float, float]],
    target: Sequence[tuple[float, float]],
) -> tuple[float, ...]:
    """求把 target 四点映射回 source 四点的透视系数(Pillow 约定,8 个)。"""
    matrix: list[list[float]] = []
    vector: list[float] = []
    for (tx, ty), (sx, sy) in zip(target, source):
        matrix.append([tx, ty, 1.0, 0.0, 0.0, 0.0, -sx * tx, -sx * ty])
        vector.append(sx)
        matrix.append([0.0, 0.0, 0.0, tx, ty, 1.0, -sy * tx, -sy * ty])
        vector.append(sy)
    try:
        solved = np.linalg.solve(np.asarray(matrix, dtype=np.float64), np.asarray(vector))
    except np.linalg.LinAlgError as exc:  # pragma: no cover - 退化四边形已在上面拦掉
        raise ImageQualityError(f"地毯四角解不出透视变换:{exc}") from None
    return tuple(float(value) for value in solved)
