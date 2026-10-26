"""场景图 → 掩码 → 四角坐标。纯计算,不碰网络。"""

from __future__ import annotations

import numpy as np
import pytest
from PIL import Image, ImageDraw

from temu_pod.imaging import (
    ImageQualityError,
    find_rug_quad,
    largest_component,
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
