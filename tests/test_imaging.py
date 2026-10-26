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
    distance_to_background,
    expand_rug_mask,
    find_rug_quad,
    inset_rug_mask,
    largest_component,
    measure_border_width,
    smooth_mask,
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
    x 100..699、y 200..599。四边形要比地毯**外扩 1px**(否则毯边那一列像素在
    双线性采样时会取到图案补边,深色图案边上会露出一圈浅色描边),所以四条边
    落在 99..699 / 199..599 而不是正好压在边界像素上。
    """
    array = _scene(box=(100, 200, 700, 600))
    quad = find_rug_quad(largest_component(white_mask(array)))

    assert len(quad) == 4
    assert quad == [(99, 199), (700, 199), (700, 600), (99, 600)]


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


def test_find_rug_quad_surrounds_a_rounded_rug():
    """圆角地毯的四角必须落在直边交点上,四边形要把整张地毯**包住**。

    极值法取到的是圆角的切点,连出来是内接四边形,四条直边都往毯心缩一圈;
    图案只铺到四边形为止,那一圈就铺不到图案,成品会像凭空多了一圈包边。
    """
    array = np.full((800, 800, 3), 40, dtype=np.uint8)
    rug = Image.new("L", (800, 800), 0)
    ImageDraw.Draw(rug).rounded_rectangle([150, 250, 650, 600], radius=60, fill=255)
    mask = np.asarray(rug) == 255
    array[mask] = (255, 255, 255)

    quad = find_rug_quad(mask)
    polygon = np.asarray(quad, dtype=np.float64)
    ys, xs = np.nonzero(mask)
    inside = _points_inside(polygon, np.stack([xs, ys], axis=1))

    # 只允许边缘一两个像素的取整误差
    assert (~inside).sum() <= 4, f"有 {(~inside).sum()} 个毯面像素落在四边形外"
    # 四边形也不能无限大:面积不超过地毯的 1.15 倍(否则图案被明显拉伸)
    area = 0.5 * abs(
        sum(quad[i][0] * quad[(i + 1) % 4][1] - quad[(i + 1) % 4][0] * quad[i][1] for i in range(4))
    )
    assert area <= mask.sum() * 1.15


def _points_inside(polygon: np.ndarray, points: np.ndarray) -> np.ndarray:
    """凸四边形包含判定(顺时针环,叉积同号)。"""
    result = np.ones(len(points), dtype=bool)
    for index in range(len(polygon)):
        x1, y1 = polygon[index]
        x2, y2 = polygon[(index + 1) % len(polygon)]
        cross = (x2 - x1) * (points[:, 1] - y1) - (y2 - y1) * (points[:, 0] - x1)
        result &= cross >= -0.5
    return result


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
    """造一张"白色毯面外圈有一道亮滚边、滚边外是接触阴影"的场景。

    结构照真实样品:毯面(纯白)→ 滚边(略暗的白,过不了阈值)→ 阴影(很暗)。
    量包边只能量到滚边外沿,阴影不算产品。
    """
    array = _scene(size=size, box=box)
    left, top, right, bottom = box
    # 滚边:亮度 224 < 默认阈值 240,所以落在掩码外面
    array[top - border:top, left:right] = (224, 224, 224)
    array[bottom:bottom + border, left:right] = (224, 224, 224)
    array[top:bottom, left - border:left] = (224, 224, 224)
    array[top:bottom, right:right + border] = (224, 224, 224)
    # 接触阴影在滚边外面,更暗
    shadow = border * 2
    array[top - shadow:top - border, left:right] = (50, 50, 50)
    array[bottom + border:bottom + shadow, left:right] = (50, 50, 50)
    array[top:bottom, left - shadow:left - border] = (50, 50, 50)
    array[top:bottom, right + border:right + shadow] = (50, 50, 50)
    return array


def test_measure_border_width_finds_the_piping_not_the_shadow():
    """包边宽度 = 毯面 → 滚边外沿;再往外的接触阴影不是产品,不能算进来。"""
    array = _scene_with_border(border=14)
    mask = largest_component(white_mask(array))

    assert abs(measure_border_width(array, mask) - 14) <= 1


def test_measure_border_width_returns_zero_without_piping():
    """平铺在地板上、毯面直接贴地的地毯不该被误判出包边。"""
    array = _scene()
    mask = largest_component(white_mask(array))

    assert measure_border_width(array, mask) == 0


def test_measure_border_width_ignores_a_missing_side():
    """只有一条边有滚边时,中位数仍要落在真实宽度上,不被缺数据的边带偏。"""
    array = _scene()
    left, top, right, bottom = 150, 200, 650, 600
    array[top - 12:top, left:right] = (224, 224, 224)
    array[top - 24:top - 12, left:right] = (50, 50, 50)
    mask = largest_component(white_mask(array))

    assert abs(measure_border_width(array, mask) - 12) <= 1


def test_measure_border_width_returns_zero_for_an_empty_mask():
    """空掩码不该抛异常,返回 0 让上层走"没有包边"的路径。"""
    array = _scene()
    mask = np.zeros(array.shape[:2], dtype=bool)

    assert measure_border_width(array, mask) == 0


def test_expand_rug_mask_absorbs_the_outer_groove():
    """滚边暗槽过不了白阈值,扩边后必须并进轮廓,否则成品比实物小一圈。"""
    array = _scene_with_border(border=14)
    mask = largest_component(white_mask(array))
    before = int(np.nonzero(mask[400, :])[0].min())

    expanded = expand_rug_mask(mask, 14)
    after = int(np.nonzero(expanded[400, :])[0].min())

    assert before - after == 14


def test_expand_rug_mask_with_zero_width_is_a_no_op():
    """没有滚边的场景不该被改动。"""
    mask = largest_component(white_mask(_scene()))
    expanded = expand_rug_mask(mask, 0)

    assert np.array_equal(expanded, mask)
    assert expanded is not mask  # 返回副本,调用方改它不会污染原掩码


def test_inset_rug_mask_pulls_the_face_inside_the_piping():
    """图案只铺毯面,所以毯面要往里让出滚边那一圈。"""
    mask = np.zeros((800, 800), dtype=bool)
    mask[200:600, 150:650] = True

    inner = inset_rug_mask(mask, 14)

    assert inner[400, 150 + 14]  # 让出 14px 后仍在毯面内
    assert not inner[400, 150 + 12]  # 让出的那一圈被切掉
    assert inner[400, 400]  # 毯心不受影响


def test_inset_rug_mask_with_zero_width_is_a_no_op():
    mask = np.zeros((800, 800), dtype=bool)
    mask[200:600, 150:650] = True

    assert np.array_equal(inset_rug_mask(mask, 0), mask)


def test_smooth_mask_removes_edge_jitter_without_moving_the_edge():
    """绒边的单像素毛刺要磨掉,但整体形状和边界位置不能变。"""
    mask = np.zeros((200, 200), dtype=bool)
    mask[50:150, 50:150] = True
    # 每隔一个像素往外鼓 1px,模拟织物绒边
    mask[50:150, 50] = False
    mask[50:150:2, 49] = True

    smoothed = smooth_mask(mask, radius=2)

    assert not smoothed[100, 49]  # 毛刺没了
    assert smoothed[100, 50:150].all()  # 毯面还在
    assert not smoothed[100, 40]  # 没有整体外扩


def test_distance_to_background_is_zero_on_and_outside_the_edge():
    """距离变换:边界像素距离为 1,往内递增,背景为 0。"""
    mask = np.zeros((9, 9), dtype=bool)
    mask[2:7, 2:7] = True
    distance = distance_to_background(mask)

    assert distance[0, 0] == 0  # 背景
    assert distance[2, 4] == 1  # 边界本身
    assert distance[4, 4] == 3  # 中心到边界 3 步
    assert distance[4, 2] == 1


def test_distance_to_background_measures_diagonals():
    """对角方向要按 √2 算,不能当 1 或 2——否则圆角处的内缩会走形。"""
    # 一块 3×3 的实心方块:(4,4) 是中心,到边界 1 步;(3,3) 是角上,
    # 最近的背景在横竖方向也是 1 步。要看对角必须让横竖被挡住。
    mask = np.zeros((7, 7), dtype=bool)
    mask[2:5, 3] = True  # 一竖条:中心点到左右背景都是 1
    mask[3, 2:5] = True  # 加一横条:中心点被围住,只能走对角
    distance = distance_to_background(mask)

    # (3,3) 的四邻都是前景,最近的背景在四个斜角 → √2
    assert abs(float(distance[3, 3]) - 2 ** 0.5) < 1e-6
