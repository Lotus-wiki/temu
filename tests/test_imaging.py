"""场景图 → 掩码 → 四角坐标。纯计算,不碰网络。"""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image, ImageDraw

from temu_pod.imaging import (
    DEFAULT_WHITE_THRESHOLD,
    ImageQualityError,
    auto_threshold,
    fill_holes,
    find_rug_quad,
    largest_component,
    measure_border_width,
    white_mask,
)


def _scene(size=(800, 800), box=(100, 200, 700, 600), bg=(200, 190, 180), rug=(255, 255, 255)):
    """造一张"地毯是纯白矩形、其余是墙地"的场景图。box = (left, top, right, bottom)。"""
    width, height = size
    array = np.zeros((height, width, 3), dtype=np.uint8)
    array[:, :] = bg
    left, top, right, bottom = box
    array[top:bottom, left:right] = rug
    return array


def test_white_mask_picks_only_white_pixels():
    array = _scene()
    mask = white_mask(array)
    assert mask.dtype == bool
    assert mask[400, 400]  # 地毯中心
    assert not mask[50, 50]  # 墙面


def test_white_mask_threshold_is_adjustable():
    array = _scene(rug=(245, 245, 245))
    assert white_mask(array, threshold=240).any()
    assert not white_mask(array, threshold=250).any()


def test_largest_component_drops_specks():
    """零散白点不该被当成地毯:只保留最大的一块。"""
    array = _scene()
    array[10:30, 10:30] = (255, 255, 255)  # 左上角一个白斑
    mask = largest_component(white_mask(array))
    assert mask[400, 400]
    assert not mask[20, 20]


def test_find_rug_quad_returns_four_corners_clockwise():
    """四角顺序必须是 左上 → 右上 → 右下 → 左下(样本 transform 的约定)。

    坐标取的是地毯最后一个像素,不是矩形边界:box=(100,200,700,600) 的白像素下标是
    x 100..699、y 200..599,把 700 当角会把图案铺到地毯外面一列。
    """
    array = _scene(box=(100, 200, 700, 600))
    quad = find_rug_quad(largest_component(white_mask(array)))

    assert len(quad) == 4
    assert quad == [(100, 200), (699, 200), (699, 599), (100, 599)]


def test_find_rug_quad_handles_a_tilted_rug():
    """斜放成菱形的方地毯:四个角都要落在真实顶点上,不能塌成外接矩形。"""
    array = np.full((800, 800, 3), 40, dtype=np.uint8)
    diamond = Image.new("L", (800, 800), 0)
    ImageDraw.Draw(diamond).polygon(
        [(400, 150), (650, 400), (400, 650), (150, 400)], fill=255
    )
    array[np.asarray(diamond) == 255] = (255, 255, 255)

    quad = find_rug_quad(largest_component(white_mask(array)))
    points = {(x, y) for x, y in quad}
    # 允许 ±3px 的角点误差(多边形光栅化的顶点会略微内缩)
    for expected in [(400, 150), (650, 400), (400, 650), (150, 400)]:
        assert any(
            abs(x - expected[0]) <= 3 and abs(y - expected[1]) <= 3 for x, y in points
        ), f"缺少角 {expected},实际 {sorted(points)}"


def test_find_rug_quad_rejects_empty_mask():
    with pytest.raises(ImageQualityError):
        find_rug_quad(np.zeros((800, 800), dtype=bool))


def test_find_rug_quad_rejects_tiny_rug():
    """地毯只占几个像素:这种场景做模板没有意义,要报错让人换图。"""
    array = _scene(box=(0, 0, 10, 10))
    with pytest.raises(ImageQualityError, match="太小"):
        find_rug_quad(largest_component(white_mask(array)))


def test_find_rug_quad_rejects_full_frame():
    """整张图都是白 = 没抠出地毯,不能静默产出一个盖满全图的模板。"""
    array = np.full((800, 800, 3), 255, dtype=np.uint8)
    with pytest.raises(ImageQualityError, match="占满"):
        find_rug_quad(largest_component(white_mask(array)))


def test_fill_holes_closes_texture_holes_without_growing():
    """织物纹理会在纯白地毯里留小暗洞,填洞后应该变回实心,且边界不变宽。"""
    array = _scene(box=(100, 200, 700, 600))
    # 地毯内部撒一圈"织物纹理"暗点 + 一个大洞
    array[300:500, 300:500][::4, ::4] = (235, 235, 235)
    array[400:420, 400:500] = (230, 230, 230)

    raw = white_mask(array)
    assert not raw[410, 450]  # 洞确实是暗的
    filled = fill_holes(largest_component(raw))
    assert filled[410, 450]  # 洞被填掉
    assert not filled[150, 400]  # 地毯外的墙地没被吃进来
    assert not filled[150, 150]


def test_fill_holes_does_not_bridge_gap_to_background_object():
    """关键差异:地毯和背景白色物体(门框饰条)之间隔一条缝时,两者不该被焊成一块。

    饰条本身是白色前景(不在填洞的管辖范围),真正要验证的是:缝隙处的背景
    不会被填成前景,饰条和地毯仍是两个独立连通域。
    """
    array = _scene(box=(100, 200, 700, 600))
    array[100:180, 300:500] = (255, 255, 255)  # 地毯上方一块白饰条,与地毯间有缝
    filled = fill_holes(white_mask(array))
    # 饰条和地毯之间的缝隙(背景)必须保持背景 —— 填洞把它填了才会把两者焊起来
    assert not filled[190, 400]
    assert filled[140, 400]  # 饰条是前景,保持不动
    # 两个连通域分开:最大连通域不包含饰条
    rug = largest_component(filled)
    assert rug[400, 400]
    assert not rug[140, 400]


def test_fill_holes_keeps_mask_without_holes_unchanged():
    array = _scene()
    assert np.array_equal(fill_holes(white_mask(array)), white_mask(array))


def test_auto_threshold_drops_below_default_for_offwhite_rug():
    """地毯亮度众数低于 255 时,阈值要自动降,否则边缘被咬掉。"""
    array = _scene(rug=(248, 248, 248))
    assert auto_threshold(array) < DEFAULT_WHITE_THRESHOLD


def test_auto_threshold_for_pure_white_rug_stays_near_default():
    """纯白地毯众数 255,降 16 后是 239 —— 与默认 240 几乎重合,不该再往下掉。"""
    array = _scene(rug=(255, 255, 255))
    assert DEFAULT_WHITE_THRESHOLD - 1 <= auto_threshold(array) <= DEFAULT_WHITE_THRESHOLD


def test_auto_threshold_boundary_for_dimmest_visible_rug():
    """默认阈值 240 下可见的地毯,众数最低是 240 → 自适应阈值 224。"""
    scene = np.full((800, 800, 3), 120, dtype=np.uint8)
    scene[200:600, 100:700] = (240, 240, 240)
    assert auto_threshold(scene) == 224


def test_auto_threshold_keeps_default_when_no_white_found():
    """默认阈值下连白色区域都没有:维持默认,让后续质量闸给出明确报错。"""
    array = _scene(rug=(150, 150, 150))
    assert auto_threshold(array) == DEFAULT_WHITE_THRESHOLD


def _scene_with_border(border=14, size=(800, 800), box=(150, 200, 650, 600)):
    """造一张"白色地毯外面围了一圈暗槽"的场景,模拟真实地毯的立体包边。"""
    array = _scene(size=size, box=box)
    left, top, right, bottom = box
    # 暗槽在掩码外侧:亮度远低于毯面,过不了纯白阈值
    array[top - border:top, left:right] = (60, 60, 60)
    array[bottom:bottom + border, left:right] = (60, 60, 60)
    array[top:bottom, left - border:left] = (60, 60, 60)
    array[top:bottom, right:right + border] = (60, 60, 60)
    return array


def test_measure_border_width_finds_the_outer_groove():
    """包边的暗槽在掩码外面,要从掩码边界往外扫才能量到。"""
    array = _scene_with_border(border=14)
    mask = largest_component(white_mask(array))

    # 量出来的是"掩码边界 → 暗槽外端"的像素数,允许 ±1 的取整误差
    assert abs(measure_border_width(array, mask) - 14) <= 1


def test_measure_border_width_returns_zero_without_a_groove():
    """平铺在地板上、没有暗槽的地毯不该被误判出包边。"""
    array = _scene()
    mask = largest_component(white_mask(array))

    assert measure_border_width(array, mask) == 0


def test_measure_border_width_ignores_a_groove_on_one_side_only():
    """只有一条边有暗槽时,中位数仍要落在真实宽度上,不被缺数据的边带偏。"""
    array = _scene()
    left, top, right, bottom = 150, 200, 650, 600
    array[top - 12:top, left:right] = (60, 60, 60)
    mask = largest_component(white_mask(array))

    assert abs(measure_border_width(array, mask) - 12) <= 1


def test_measure_border_width_returns_zero_for_an_empty_mask():
    """空掩码不该抛异常,返回 0 让上层走"没有包边"的路径。"""
    array = _scene()
    mask = np.zeros(array.shape[:2], dtype=bool)

    assert measure_border_width(array, mask) == 0
