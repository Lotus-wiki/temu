"""切片资产合成:场景 + 掩码 + 四角 → 平台要的 5 张 PNG。纯计算,不碰网络。"""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image

from temu_pod.imaging import (
    ImageQualityError,
    expand_rug_mask,
    find_rug_quad,
    largest_component,
    white_mask,
)
from temu_pod.slices import build_slice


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


def test_top_layer_is_transparent_without_piping():
    """没有滚边的地毯,顶层必须全透明——多一层 alpha 就会在毯边糊一圈脏边。"""
    top = np.asarray(_assets()["layer_01_003"].image)

    assert top[:, :, 3].max() == 0
    assert set(np.unique(top[:, :, 3]).tolist()) == {0}


def _piped_assets(border=14):
    """带滚边的场景 + 掩码,按正式管线的顺序合成切片。"""
    scene, mask, _ = _scene_with_border(border)
    outline = expand_rug_mask(mask, border)
    quad = find_rug_quad(outline)
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    assets = build_slice(
        scene, mask, quad, pattern=pattern, border_width=border
    )
    return {asset.field_name: asset for asset in assets}


def test_pattern_covers_the_piping_band():
    """有滚边时图案铺满整张地毯(含滚边),不再在毯面边缘截断。

    用户要的效果:图案一直印到地毯外沿,滚边的立体感靠顶层明暗保留,而不是
    靠一圈没印花的白边。
    """
    assets = _piped_assets(border=14)
    base = np.asarray(assets["layer_01_002"].image)[:, :, 3]
    mask_alpha = np.asarray(assets["mask_01_01"].image)[:, :, 3]
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    # 白底和蒙版都覆盖产品轮廓(含滚边),两者必须完全对齐
    assert base[400, 140] > 127
    assert np.array_equal(mask_alpha, base)
    # 滚边位置上铺的仍是图案(红色),只是被滚边明暗压暗了
    rim = tuple(int(v) for v in preview[400, 140])
    assert rim[0] > 0 and rim[1] == 0 and rim[2] == 0
    assert rim[0] < int(preview[400, 400][0])
    assert tuple(int(v) for v in preview[400, 400]) == (255, 0, 0)


def test_piping_layer_is_a_black_shading_overlay_not_photo_pixels():
    """顶层是纯黑明暗层:滚边比毯面暗多少就压多少,不把图案盖掉。

    照片像素会把图案整圈盖住,换任何图案滚边都是一条白边;纯黑 + alpha 在
    normal 合成下等于逐像素乘法压暗,图案印上去照样在靠外那半圈暗下去。
    """
    assets = _piped_assets(border=14)
    edge = np.asarray(assets["layer_01_003"].image)
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    assert edge[400, 140][3] > 127  # 滚边圈有明暗
    assert tuple(int(v) for v in edge[400, 140][:3]) == (0, 0, 0)
    assert edge[400, 400][3] == 0  # 毯面不上叠
    # 图案红通道 = 255 * (1 - alpha),说明它不是被盖住而是被压暗
    alpha = edge[400, 140][3] / 255.0
    assert abs(float(preview[400, 140][0]) - 255 * (1 - alpha)) <= 2


def test_shading_sits_inside_the_pattern_clip():
    """明暗层一个像素都不能越出 `mask_01_01`,否则会在毯边压出一道黑描边。

    图案裁剪和明暗层用的是同一份轮廓、同一个缩放函数;两者错开一像素,毯边
    外那一圈地板上就会出现半透明的黑边,放大看像描边不像包边。
    """
    assets = _piped_assets(border=14)
    edge = np.asarray(assets["layer_01_003"].image)[:, :, 3]
    clip = np.asarray(assets["mask_01_01"].image)[:, :, 3] > 0

    assert not np.any((edge > 0) & ~clip), "明暗层越出了图案裁剪范围"


def test_shading_reaches_inside_the_face_for_the_rolled_edge():
    """卷边的暗部有一半落在毯面内侧,明暗带必须往里铺,不能只画外面那条。

    真实地毯的剖面是「毯面 → 内侧凹槽 → 受光脊 → 卷下去的暗面」。只画掩码
    外面那一窄条,成品上就是一条细线,看着像描边,不像压出来的包边。
    """
    scene, mask, _ = _scene_with_border(14)
    array = np.asarray(scene).copy()
    # 毯面里侧一圈比毯心暗一点点(仍在白阈值之上,不改变掩码形状)
    array[200:210, 150:650] = (243, 243, 243)
    array[590:600, 150:650] = (243, 243, 243)
    array[200:600, 150:160] = (243, 243, 243)
    array[200:600, 640:650] = (243, 243, 243)
    scene = Image.fromarray(array)
    outline = expand_rug_mask(mask, 14)
    assets = {
        asset.field_name: asset
        for asset in build_slice(scene, mask, find_rug_quad(outline), border_width=14)
    }
    edge = np.asarray(assets["layer_01_003"].image)[:, :, 3]

    # 毯面内侧 5px 处在凹槽上,要有明暗;毯心必须干净
    assert edge[205, 400] > 0
    assert edge[400, 155] > 0
    assert edge[400, 400] == 0


def test_bright_rim_highlight_is_capped():
    """滚边比毯面亮时叠白色提亮,但必须封顶,否则深色图案边上会褪成灰。

    照片里滚边发亮是因为它是白绒面;一旦印上图案,那条脊只该跟着图案自身的
    明暗。不提亮则丢了卷边的立体感,提太多则深色图案在边上被洗白。
    """
    array = np.full((800, 800, 3), 180, dtype=np.uint8)
    array[200:600, 150:650] = (232, 232, 232)  # 毯面
    # 左边/上边/下边的滚边比毯面亮,右边的滚边比毯面暗
    array[186:200, 150:650] = (255, 255, 255)
    array[600:614, 150:650] = (255, 255, 255)
    array[200:600, 136:150] = (255, 255, 255)
    array[200:600, 650:664] = (200, 200, 200)
    scene = Image.fromarray(array)
    # 毯面亮度 232 低于默认白阈值,这里直接给掩码,不走抠图
    mask = np.zeros((800, 800), dtype=bool)
    mask[200:600, 150:650] = True
    outline = expand_rug_mask(mask, 14)
    assets = {
        asset.field_name: asset
        for asset in build_slice(scene, mask, find_rug_quad(outline), border_width=14)
    }
    edge = np.asarray(assets["layer_01_003"].image)

    assert edge[400, 140][3] > 0
    # 提亮层是白色,但 alpha 不超过 _HIGHLIGHT_CAP
    assert tuple(int(v) for v in edge[400, 140][:3]) == (255, 255, 255)
    assert edge[400, 140][3] <= round(0.08 * 255)
    # 压暗的那一侧仍是纯黑
    assert tuple(int(v) for v in edge[400, 660][:3]) == (0, 0, 0)


def test_piping_does_not_change_the_preview_outside_the_rug():
    """顶层只能在滚边圈内,地毯外的场景一个像素都不能动。"""
    assets = _piped_assets(border=14)
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    assert tuple(int(v) for v in preview[50, 400]) == (200, 190, 180)
    assert tuple(int(v) for v in preview[400, 60]) == (200, 190, 180)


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


def test_preview_carries_the_pattern_all_the_way_to_the_rug_edge():
    """图案要铺到轮廓最后一个像素,边缘不做任何压暗(参考 demo.jpg 的硬过渡)。

    地毯 box=(100,200,700,600),白像素下标 x 100..699;边缘内侧 x=100 必须是
    和毯心一模一样的图案色,亮度不许掉。
    """
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    assets = {asset.field_name: asset for asset in build_slice(*_scene(), pattern=pattern)}
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    center = tuple(int(v) for v in preview[400, 400])
    edge = tuple(int(v) for v in preview[400, 100])
    assert edge == center == (255, 0, 0)
    # 边缘外面紧邻的像素已经是场景,过渡是硬的
    assert tuple(int(v) for v in preview[400, 99]) == (200, 190, 180)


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
    """场景 + 四周各一圈暗槽,模拟真实地毯的立体包边。"""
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


def test_expanded_outline_puts_the_pattern_over_the_rim():
    """包边场景:轮廓外扩后,图案从暗槽外沿就开始铺,不再是一圈背景色。

    外扩属于掩码阶段(上游 `template_pipeline` 负责),这里验证 `build_slice`
    拿着扩好的掩码能产出正确的资产:蒙版、白底、预览三者边界一致,且边缘
    没有任何压暗。
    """
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    scene, mask, _ = _scene_with_border()
    expanded = expand_rug_mask(mask, 14)
    quad = find_rug_quad(expanded)
    assets = {
        asset.field_name: asset
        for asset in build_slice(scene, expanded, quad, pattern=pattern)
    }
    base = np.asarray(assets["layer_01_002"].image)[:, :, 3]
    mask_alpha = np.asarray(assets["mask_01_01"].image)[:, :, 3]
    preview = np.asarray(assets["preview_01"].image.convert("RGB"))

    # 白掩码左边界是 150,暗槽在 136..149;扩完之后 140 算地毯
    assert base[400, 140] == 255
    assert mask_alpha[400, 140] == 255
    assert np.array_equal(mask_alpha, base)
    # 滚边位置铺的是图案,且与毯心完全同色(参考图的效果:没有压暗)
    assert tuple(int(v) for v in preview[400, 140]) == (255, 0, 0)
    assert tuple(int(v) for v in preview[400, 400]) == (255, 0, 0)


def test_expanded_outline_keeps_the_five_asset_structure():
    """扩轮廓不改变资产清单,否则切片 JSON 的 assets[] 引用会断。"""
    scene, mask, _ = _scene_with_border()
    expanded = expand_rug_mask(mask, 14)
    with_border = {
        asset.field_name for asset in build_slice(scene, expanded, find_rug_quad(expanded))
    }
    without = {asset.field_name for asset in build_slice(*_scene())}

    assert with_border == without == {
        "preview_01",
        "layer_01_001",
        "layer_01_002",
        "mask_01_01",
        "layer_01_003",
    }


def test_preview_keeps_the_rug_interior_exactly_on_the_pattern():
    """毯面内部的图案必须是原样,不能被任何叠层抹掉几个亮度。"""
    pattern = Image.new("RGB", (300, 300), (255, 0, 0))
    assets = {asset.field_name: asset for asset in build_slice(*_scene(), pattern=pattern)}

    assert assets["preview_01"].image.getpixel((400, 400))[:3] == (255, 0, 0)
