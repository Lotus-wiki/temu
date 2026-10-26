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
from temu_pod.imaging import ImageQualityError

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

    `border_width` 是地毯包边(滚边)的宽度,用场景图原图像素。给了就把图案的
    铺贴范围往里缩这么多,让背景层里的立体滚边露出来;不给则图案铺到毯边。
    """
    source = _as_rgb_image(scene)
    source_mask = _as_mask(mask, source.size)
    corners = _scaled_quad(quad, source.size, size)
    _reject_degenerate_quad(corners)

    background = source.resize((size, size), Image.LANCZOS).convert("RGBA")
    rug_alpha = _resize_mask(source_mask, (size, size))
    # 图案只铺到滚边内侧:滚边是地毯的工艺立体结构,盖住就成了一块平布
    pattern_alpha = rug_alpha
    if border_width:
        pattern_alpha = _inset_mask(rug_alpha, size, border_width, source.size)

    base = _white_with_alpha(rug_alpha)
    mask_image = _white_with_alpha(pattern_alpha)
    # 有滚边时不叠阴影:滚边本身(背景层里的暗槽+高光+缓坡)就是工艺的立体
    # 表达,再压一圈深灰只会把图案边缘糊脏。没滚边才需要阴影补立体感。
    # 资产结构必须保持 5 张,有滚边时给一张全透明的阴影层。
    if border_width:
        edge = _transparent(size)
    else:
        edge = _edge_shadow(rug_alpha, size)
    preview = _render_preview(background, pattern_alpha, corners, pattern, size, edge)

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


def _transparent(size: int) -> Image.Image:
    """全透明的占位层。平台切片 JSON 固定引用 5 张资产,不能少传。"""
    return Image.new("RGBA", (size, size), (0, 0, 0, 0))


def _edge_shadow(alpha: np.ndarray, size: int) -> Image.Image:
    """贴边压边:贴地毯边缘叠几圈同心实线,alpha 按 `EDGE_SHADOW_BANDS` 分档。

    真实样本(`layer_01_003`)的 alpha 直方图是几个尖峰(4/12/24/41/64),不是
    连续渐变——压边由若干圈线叠成,模拟编织地毯的层叠厚度。所以这里按**到边缘
    的像素距离**分档着色:第 k 次腐蚀剩下的像素,就是离边缘至少 k 像素的区域。

    压边**只在地毯内侧**:毯外 alpha 恒为 0,否则会在场景上糊一圈脏边。
    """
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


def _render_preview(
    background: Image.Image,
    paste_alpha: np.ndarray,
    quad: Sequence[tuple[float, float]],
    pattern: Image.Image | np.ndarray | None,
    size: int,
    edge: Image.Image | None = None,
) -> Image.Image:
    """预览图 = 背景 + 图案铺进地毯 + 压边层。整张不透明,用于人工核对模板效果。

    `paste_alpha` 是图案**实际铺到的范围**(有滚边时已往里让出);预览必须和
    平台用同一份范围,否则本地看着对、平台出来图案盖住滚边。

    压边层(`layer_01_003`)平台渲染时会盖在图案上,这里必须同样合成进来,
    否则本地预览看不见压边,和平台出图对不上。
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
    # 压边是"深色 + 低 alpha"的 RGBA,用 alpha 合成,不能直接 paste
    if edge is not None:
        preview = Image.alpha_composite(preview.convert("RGBA"), edge)
    return preview.convert("RGBA")


def _inset_mask(
    mask: np.ndarray,
    size: int,
    border_width: int,
    source_size: tuple[int, int],
) -> np.ndarray:
    """把地毯掩码往里收一圈 `border_width`(场景图原图像素),让出包边。

    包边是地毯的工艺立体结构(外侧暗槽 + 顶部高光 + 内侧缓坡),它本来就在
    背景层里。图案如果铺到最外沿就会把它整个盖平,看起来像一块印花布。
    这里只缩图案的铺贴范围,不动 `layer_01_002`/`layer_01_003` 的地毯轮廓。
    """
    scale = size / float(source_size[0])
    radius = max(1, int(round(border_width * scale)))
    # 用欧氏距离变换而不是反复 3×3 腐蚀:后者是切比雪夫距离,45° 方向的轮廓
    # 会比横竖方向收得慢,圆角处因此出现台阶。距离变换各方向一致,转角圆滑。
    distance = _distance_to_background(mask.astype(bool))
    return mask.astype(bool) & (distance > radius)


def _distance_to_background(mask: np.ndarray) -> np.ndarray:
    """每个前景像素到最近背景像素的欧氏距离;背景像素本身为 0。

    两遍扫描的 chamfer 距离变换:正向扫左上/上/右上,反向扫右下/下/左下,
    对角步长取 √2。对腐蚀用途来说精度足够,而且不需要 scipy。

    顺序扫描用 `np.minimum` 无法表达"当前值依赖刚更新过的邻居",所以按行做
    前向/后向传播,每行内再按列方向递推。
    """
    height, width = mask.shape
    diagonal = float(2 ** 0.5)
    distance = np.where(mask, np.inf, 0.0)
    columns = np.arange(width, dtype=np.float64)

    def forward(row: np.ndarray) -> np.ndarray:
        # 行内从左往右的递推 d[x] = min(d[x], d[x-1] + 1) 等价于
        # d[x] = min_j(d[j] + x - j) = x + min_j(d[j] - j),取前缀最小值即可
        return np.minimum(row, columns + np.minimum.accumulate(row - columns))

    def backward(row: np.ndarray) -> np.ndarray:
        # 反向同理:d[x] = min_j(d[j] + j - x) = -x + min_j(d[j] + j),后缀最小值
        flipped = np.minimum.accumulate((row + columns)[::-1])[::-1]
        return np.minimum(row, flipped - columns)

    for y in range(height):
        row = distance[y]
        if y > 0:
            above = distance[y - 1]
            row = np.minimum(row, above + 1.0)
            row[1:] = np.minimum(row[1:], above[:-1] + diagonal)
            row[:-1] = np.minimum(row[:-1], above[1:] + diagonal)
        distance[y] = forward(row)

    for y in range(height - 1, -1, -1):
        row = distance[y]
        if y < height - 1:
            below = distance[y + 1]
            row = np.minimum(row, below + 1.0)
            row[1:] = np.minimum(row[1:], below[:-1] + diagonal)
            row[:-1] = np.minimum(row[:-1], below[1:] + diagonal)
        distance[y] = backward(row)

    return np.where(mask, distance, 0.0)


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
