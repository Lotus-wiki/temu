"""切片资产合成:场景 + 掩码 + 四角 → 平台要的 5 张 PNG。纯计算,不碰网络。"""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from temu_pod.imaging import ImageQualityError, find_rug_quad, largest_component, white_mask
from temu_pod.slices import EDGE_SHADOW_BANDS, EDGE_SHADOW_MAX_ALPHA, build_slice


def _scene(size=(800, 800), box=(100, 200, 700, 600)):
    """造一张"地毯是纯白矩形、其余是墙面"的场景图和它的掩码、四角。"""
    width, height = size
    array = np.zeros((height, width, 3), dtype=np.uint8)
    array[:, :] = (200, 190, 180)
    left, top, right, bottom = box
    array[top:bottom, left:right] = (255, 255, 255)
    image = Image.fromarray(array)
    mask = largest_component(white_mask(array))
    return image, mask, find_rug_quad(mask)


def _assets(**kwargs):
    return {asset.field_name: asset for asset in build_slice(*_scene(**kwargs))}


def test_build_slice_produces_the_five_platform_assets():
    """字段名与 kind 必须和平台样本一致,否则切片 JSON 引用不到资产。"""
    assets = _assets()

    assert set(assets) == {
        "preview_01",
        "layer_01_001",
        "layer_01_002",
        "mask_01_01",
        "layer_01_003",
    }
    assert assets["preview_01"].kind == "preview"
    assert assets["mask_01_01"].kind == "mask"
    assert {name for name, asset in assets.items() if asset.kind == "layer"} == {
        "layer_01_001",
        "layer_01_002",
        "layer_01_003",
    }


def test_every_asset_is_square_rgba_at_the_platform_minimum():
    """平台要求 CAROUSEL 每片 1:1 且边长 ≥800,本地产物必须一次就合规。"""
    for asset in _assets().values():
        assert asset.image.mode == "RGBA"
        assert asset.image.size == (800, 800)


def test_background_layer_keeps_the_scene():
    background = _assets()["layer_01_001"].image

    assert background.size == (800, 800)
    assert background.getpixel((50, 50)) == (200, 190, 180, 255)  # 墙面
    assert background.getpixel((400, 400)) == (255, 255, 255, 255)  # 白色地毯


def test_base_layer_and_mask_carry_the_rug_alpha():
    """底层是"白底 + 地毯 alpha";蒙版是同一份 alpha 的白色图,两者必须对齐。"""
    assets = _assets()
    base = assets["layer_01_002"].image
    mask = assets["mask_01_01"].image

    for image in (base, mask):
        assert image.getpixel((400, 400))[3] == 255  # 地毯里面
        assert image.getpixel((50, 50))[3] == 0  # 地毯外面
    assert base.getpixel((400, 400))[:3] == (255, 255, 255)
    assert mask.getpixel((400, 400))[:3] == (255, 255, 255)


def test_edge_shadow_only_hugs_the_rug_edge():
    """顶层是贴边压边:alpha 不能超过 64(真实样本的上限),地毯中心要干净。"""
    alpha = np.asarray(_assets()["layer_01_003"].image)[:, :, 3]

    assert alpha.max() <= EDGE_SHADOW_MAX_ALPHA
    assert alpha[400, 400] == 0  # 地毯中心无压边
    assert alpha[400, 105] > 0  # 左边缘内侧有一点
    assert alpha[50, 400] == 0  # 地毯外面没有


def test_edge_shadow_is_banded_not_a_smooth_gradient():
    """压边必须是几圈离散台阶(真实样本 alpha 只有 4/12/24/41/64 五个值)。

    连续渐变会糊成一片灰晕,做不出编织地毯的层叠压边感。
    """
    alpha = np.asarray(_assets()["layer_01_003"].image)[:, :, 3]
    levels = set(np.unique(alpha).tolist()) - {0}

    assert levels == {band[1] for band in EDGE_SHADOW_BANDS}
    # 最外圈满强度紧贴边缘,往里逐级变淡
    row = alpha[400]
    edge_x = int(np.nonzero(row)[0].min())
    assert row[edge_x] == EDGE_SHADOW_MAX_ALPHA


def test_preview_warps_the_pattern_into_the_rug():
    """预览图 = 图案铺进地毯 + 保留场景,整张不透明,用来人工核对模板长什么样。"""
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    assets = {
        asset.field_name: asset
        for asset in build_slice(*_scene(), pattern=pattern)
    }
    preview = assets["preview_01"].image

    assert preview.getpixel((400, 400))[:3] == (255, 0, 0)  # 地毯上铺了图案
    assert preview.getpixel((40, 40))[:3] == (200, 190, 180)  # 地毯外还是场景
    assert np.asarray(preview)[:, :, 3].min() == 255


def test_preview_includes_the_edge_bands():
    """预览图必须把压边层合成进去。

    平台渲染时 `layer_01_003` 会盖在图案上;预览图是本地唯一能眼睛核对的地方,
    漏掉压边就会出现"本地看着没有、平台上却有"的错觉。
    """
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    assets = {asset.field_name: asset for asset in build_slice(*_scene(), pattern=pattern)}
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    # 地毯左边缘内侧的像素被压边压暗,明显暗于毯面中心的纯红图案
    center = preview[400, 400]
    edge = preview[400, 104]
    assert int(edge.sum()) < int(center.sum()) - 30
    # 压边只在地毯内:外面的场景色原样保留
    assert tuple(preview[40, 40]) == (200, 190, 180)


def test_preview_falls_back_to_a_placeholder_without_a_pattern():
    """没有样本图案时也要能出一张能看懂的预览,而不是空白图。"""
    preview = _assets()["preview_01"].image

    assert preview.getpixel((400, 400))[3] == 255
    assert preview.getpixel((400, 400))[:3] != (255, 255, 255)


def test_small_scene_is_scaled_up_to_the_platform_minimum():
    """场景图小于 800 时要放大,四角坐标同步缩放,否则模板会错位。"""
    scene, mask, quad = _scene(size=(400, 400), box=(50, 100, 350, 300))
    assets = {asset.field_name: asset for asset in build_slice(scene, mask, quad)}

    for asset in assets.values():
        assert asset.image.size == (800, 800)
    # 原图 (200, 200) 是地毯中心,放大后应落在 (400, 400)
    assert assets["layer_01_002"].image.getpixel((400, 400))[3] == 255
    assert assets["layer_01_002"].image.getpixel((10, 10))[3] == 0


def test_build_slice_rejects_a_degenerate_quad():
    """四角共线时给不出透视变换,要明确报错而不是产出一张糊图。"""
    scene, mask, _ = _scene()
    with pytest.raises(ImageQualityError, match="一条线"):
        build_slice(scene, mask, [(0, 0), (200, 200), (400, 400), (600, 600)])


def _scene_with_border(border=14):
    """场景 + 左侧和上方各一圈暗槽,模拟真实地毯的立体包边。"""
    array = np.zeros((800, 800, 3), dtype=np.uint8)
    array[:, :] = (200, 190, 180)
    left, top, right, bottom = 150, 200, 650, 600
    array[top - border:top, left:right] = (60, 60, 60)
    array[bottom:bottom + border, left:right] = (60, 60, 60)
    array[top:bottom, left - border:left] = (60, 60, 60)
    array[top:bottom, right:right + border] = (60, 60, 60)
    array[top:bottom, left:right] = (255, 255, 255)
    image = Image.fromarray(array)
    mask = largest_component(white_mask(array))
    return image, mask, find_rug_quad(mask)


def test_border_width_expands_the_rug_outline_over_the_groove():
    """有包边时地毯轮廓要往外扩到暗槽外沿,否则成品比照片里的地毯小一圈。"""
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    scene, mask, quad = _scene_with_border()
    assets = {
        asset.field_name: asset
        for asset in build_slice(scene, mask, quad, pattern=pattern, border_width=14)
    }
    base = np.asarray(assets["layer_01_002"].image)[:, :, 3]
    mask_alpha = np.asarray(assets["mask_01_01"].image)[:, :, 3]
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    # 白掩码左边界是 150,暗槽在 136..149;扩完之后 140 已经算地毯
    assert base[400, 140] == 255
    # 图案铺满整张地毯(含滚边),蒙版和白底完全一致
    assert mask_alpha[400, 140] == 255
    assert np.array_equal(mask_alpha, base)
    # 预览里滚边位置铺的是图案(不是背景的木色),并按滚边暗槽显著压暗
    assert tuple(int(v) for v in preview[400, 400]) == (255, 0, 0)
    rim_luminance = float(preview[400, 140].mean())
    assert rim_luminance < 100  # 暗槽:深色立体边
    # 内圈(高光/缓坡)不至于压成一片死黑,要和暗槽拉开层次
    assert float(preview[400, 168].mean()) > rim_luminance


def test_border_width_shades_the_rim_onto_the_pattern():
    """图案铺满滚边后,滚边的受光暗部必须压进阴影层,否则滚边是条死平的色带。"""
    scene, mask, quad = _scene_with_border()
    assets = {
        asset.field_name: asset
        for asset in build_slice(scene, mask, quad, border_width=14)
    }

    alpha = np.asarray(assets["layer_01_003"].image)[:, :, 3]
    # 暗槽(亮度 60 vs 毯面 255)被压得很重
    assert alpha[400, 140] > 0
    # 毯面中心不该有阴影
    assert alpha[400, 400] == 0


def test_border_width_keeps_the_five_asset_structure():
    """不论有没有包边,资产清单都得是那 5 张,否则切片 JSON 引用会断。"""
    scene, mask, quad = _scene_with_border()
    with_border = {asset.field_name for asset in build_slice(scene, mask, quad, border_width=14)}
    without = {asset.field_name for asset in build_slice(scene, mask, quad)}

    assert with_border == without == {
        "preview_01",
        "layer_01_001",
        "layer_01_002",
        "mask_01_01",
        "layer_01_003",
    }


def test_preview_keeps_the_rug_interior_exactly_on_the_pattern():
    """羽化只能软化边界,毯面内部的图案必须是原样,不能被抹掉几个亮度。"""
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    assets = {asset.field_name: asset for asset in build_slice(*_scene(), pattern=pattern)}

    assert assets["preview_01"].image.getpixel((400, 400))[:3] == (255, 0, 0)
