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
from temu_pod.imaging import ImageQualityError, expand_rug_mask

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
    """把一张场景图和它的毯面掩码/四角,合成平台切片要的全部资产。

    `quad` 用场景图原图像素坐标,这里统一缩放到 `size` 见方;返回顺序与真实样本的
    assets[] 一致(预览、背景、底层、蒙版、顶层)。

    `mask` 是**毯面**(纯白印刷区),`quad` 也在这份掩码上求。`border_width`
    是毯面外面那一圈滚边的宽度:给了就以"毯面 + 滚边"当产品轮廓,图案铺到
    毯面边缘,滚边按原图明暗还原到顶层——成品四周就有一圈真的包边。

    三层的职责要分开:
    - `layer_01_002` 白底用**产品轮廓**(毯面 + 滚边)——滚边那圈显示白色;
    - `mask_01_01` 用**毯面**——图案铺到毯面边缘;
    - `layer_01_003` 是滚边圈,颜色直接取场景图原始像素——照片里滚边的高光、
      暗压、编织纹理都保留,比手画一条灰带真实得多。

    边缘一律用抗锯齿的软 alpha:白阈值抠出来的边界带织物绒边的毛刺,放大成
    切片后就是一排台阶。
    """
    source = _as_rgb_image(scene)
    face = _as_mask(mask, source.size)
    border = border_width or 0
    # 产品轮廓 = 毯面 + 滚边外侧暗部。滚边是圆的,靠外那半圈受光滚落、过不了
    # 白阈值,得外扩进来;但只到滚边外沿,再往外是投在地上的阴影,不属于产品。
    outline = expand_rug_mask(face, border) if border else face.copy()

    corners = _scaled_quad(quad, source.size, size)
    _reject_degenerate_quad(corners)

    background = source.resize((size, size), Image.LANCZOS).convert("RGBA")
    face_alpha = _resize_alpha(face, (size, size))
    outline_alpha = _resize_alpha(outline, (size, size))
    # 滚边圈 = 轮廓减去毯面。实测滚边就落在掩码**外面**那条带上(白阈值止于
    # 毯面高光,滚边因为圆弧受光滚落、亮度过不了阈值),所以不往里收——往里
    # 收会把真正的印刷区一起盖掉,成品图案比实物小一圈。
    band_alpha = np.clip(outline_alpha - face_alpha, 0.0, 1.0)

    base = _white_with_alpha(outline_alpha)
    mask_image = _white_with_alpha(face_alpha)
    preview = _render_preview(background, face_alpha, corners, pattern, size)
    # 顶层把滚边按照片原样还原:颜色取自场景图,透明度只在滚边那一圈
    edge = _band_overlay(background, band_alpha)
    preview = Image.alpha_composite(preview, edge)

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


def _resize_alpha(mask: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """掩码缩放到切片尺寸,返回 0..1 的**软** alpha。

    用双线性而不是最近邻:场景图通常是 1536 见方,缩到 800 时最近邻会丢掉
    细节、把边界做成台阶;硬 0/255 贴图再放到地毯边缘,那排台阶就原样留在
    成品上。软 alpha 让边界自然过渡一个像素,才是照片里地毯绒边的样子。
    """
    image = Image.fromarray(mask.astype(np.uint8) * 255, mode="L")
    if image.size != size:
        image = image.resize(size, Image.LANCZOS)
    alpha = np.asarray(image, dtype=np.float32) / 255.0
    # LANCZOS 会有轻微过冲(负值和 >1),裁回合法区间
    return np.clip(alpha, 0.0, 1.0)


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
    array[:, :, 3] = (alpha * 255.0).round().astype(np.uint8)
    return Image.fromarray(array, mode="RGBA")


def _band_overlay(background: Image.Image, band: np.ndarray) -> Image.Image:
    """把滚边那一圈按场景图原样抠成顶层,其余全透明。

    滚边是产品自己的立体工艺,照片里已经有完整的光影;单独画一条灰带只会
    得到假的硬边。直接取原图对应像素、透明度限定在滚边圈,平台按 normal 叠在
    图案上就还原成一模一样的滚边。
    """
    array = np.asarray(background.convert("RGBA")).copy()
    array[:, :, 3] = (band * 255.0).round().astype(np.uint8)
    return Image.fromarray(array, mode="RGBA")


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
