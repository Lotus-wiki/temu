"""场景图 → 切片资产(平台自建模板要的那 5 张 PNG)。

平台渲染只认切片资产 + 切片 JSON,PSD 只是存档。所以这里不碰 PSD,专注把
「1 张场景图」拆成:背景 / 底层 / 蒙版 / 顶层阴影 / 预览。真实样本(公开 OSS,
`v2/mockup/template-parse-json/...`)的结构:
- `layer_01_001` 整张场景,alpha 全 255;
- `layer_01_002` 白底,alpha = 地毯区域;
- `mask_01_01` 白底 + 同一份 alpha(真实样本里 rgb 恒为 255);
- `layer_01_003` 深灰贴边内阴影,alpha 上限 64;
- `preview_01` 图案铺进地毯后的成品图,alpha 全 255。

`layer_01_003` 是给"立体包边地毯"留的槽位。我们做的是**平印花地垫**
(参考图 `data/scenes/demo.jpg`:图案一直铺到轮廓,边上没有任何压暗、没有
滚边、没有阴影),所以这 5 张资产照传,但 `layer_01_003` 是全透明的。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

import numpy as np

from PIL import Image

from temu_pod.config import TEMPLATE_SLICE_SIZE
from temu_pod.imaging import ImageQualityError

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
) -> list[SliceAsset]:
    """把一张场景图和它的地毯掩码/四角,合成平台切片要的全部资产。

    `quad` 用场景图原图像素坐标,这里统一缩放到 `size` 见方;返回顺序与真实样本的
    assets[] 一致(预览、背景、底层、蒙版、顶层)。

    `mask` 要已经是**整块地毯的轮廓**(包括可能存在的滚边),`quad` 也要在这份
    轮廓上求——蒙版、四角、切片 JSON 的 transform 必须是同一条边,否则图案会
    偏出地毯。

    图案**铺满整张地毯直到轮廓**,边缘是"地面 → 图案"的干净过渡——参考图
    `data/scenes/demo.jpg` 里的真机效果就是这样:没有包边、没有贴边阴影、
    没有烫印压痕。地毯边缘那圈暗是地面本身暗,不是地毯的阴影,所以这里不
    额外加任何压暗。
    """
    source = _as_rgb_image(scene)
    source_mask = _as_mask(mask, source.size)
    corners = _scaled_quad(quad, source.size, size)
    _reject_degenerate_quad(corners)

    background = source.resize((size, size), Image.LANCZOS).convert("RGBA")
    rug_alpha = _resize_mask(source_mask, (size, size))

    base = _white_with_alpha(rug_alpha)
    mask_image = _white_with_alpha(rug_alpha)
    preview = _render_preview(background, rug_alpha, corners, pattern, size)
    # 平台切片固定引用 5 张资产。我们做平印花地垫,顶层不叠任何压暗,
    # 但槽位得占着,否则切片 JSON 的 assets[] 引用会断。
    edge = _transparent(size)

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
    """全透明的占位层:平台切片固定要 5 张资产,这张就是"不叠任何东西"。"""
    return Image.new("RGBA", (size, size), (0, 0, 0, 0))


def _render_preview(
    background: Image.Image,
    paste_alpha: np.ndarray,
    quad: Sequence[tuple[float, float]],
    pattern: Image.Image | np.ndarray | None,
    size: int,
) -> Image.Image:
    """预览图 = 背景 + 图案铺进地毯。整张不透明,用于人工核对模板效果。

    `paste_alpha` 是图案**实际铺到的范围**;预览必须和平台用同一份蒙版,否则
    本地看着对、平台出来图案位置不对。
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
