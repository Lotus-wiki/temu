"""场景图 → 地毯掩码 → 四角坐标。

第一版走纯白阈值:按用户拍板的方案,场景图是"纯白无图案的地毯 + 墙面/地板",
白色像素就是地毯区域。优点是零模型、可复现、结果能人工核对;代价是对渐变
或带阴影的场景不友好——这类图会被下面的质量闸直接拒掉,而不是悄悄产废模板。
"""

from __future__ import annotations

import numpy as np

from PIL import Image

# 纯白判定的默认阈值:三个通道都要 >= 这个值。真实场景图常有轻微噪点,
# 卡在 255 会把地毯抠成筛子,240 是留了余量的经验值。
DEFAULT_WHITE_THRESHOLD = 240

# 地毯面积占比的合理区间。太小说明没识别到,太大说明整张图都被判成了白色
# (场景图不合格或阈值过高),两种情况都该让人换图而不是继续做模板。
MIN_RUG_AREA_RATIO = 0.02
MAX_RUG_AREA_RATIO = 0.95

# 自适应阈值的两个参数:真实白地毯因光照/织物纹理,亮度常卡在阈值线上
# (实测有场景地毯亮度众数 245,默认 240 会把上缘咬掉一块)。做法:先按默认
# 阈值找出大致地毯区,取它的亮度众数当"地毯白",再降 AUTO_THRESHOLD_DROP
# 作为实际阈值;但最多降到 AUTO_THRESHOLD_FLOOR,防止把地板木纹也吃进来。
AUTO_THRESHOLD_DROP = 16
AUTO_THRESHOLD_FLOOR = 200


class ImageQualityError(Exception):
    """场景图不满足做模板的条件。消息要能直接告诉用户换什么图。"""


def load_rgb(source) -> np.ndarray:
    """把图片文件/路径/PIL 图像统一成 HxWx3 的 uint8 RGB 数组。"""
    image = source if isinstance(source, Image.Image) else Image.open(source)
    return np.asarray(image.convert("RGB"), dtype=np.uint8)


def white_mask(rgb: np.ndarray, threshold: int = DEFAULT_WHITE_THRESHOLD) -> np.ndarray:
    """三通道都不低于阈值的像素判为地毯,返回 HxW 布尔数组。"""
    if rgb.ndim != 3 or rgb.shape[2] < 3:
        raise ImageQualityError("场景图必须是彩色图(至少 3 个通道)")
    return np.all(rgb[:, :, :3] >= threshold, axis=2)


def auto_threshold(rgb: np.ndarray) -> int:
    """按场景图自适应出比默认阈值更贴合"地毯白"的阈值。

    先用默认阈值找大致地毯区,取该区域亮度众数,再降 `AUTO_THRESHOLD_DROP`。
    没找到白色区域就维持默认阈值(后续质量闸会给出更明确的报错)。
    """
    rough = largest_component(white_mask(rgb))
    if not rough.any():
        return DEFAULT_WHITE_THRESHOLD
    luminance = rgb.astype(np.int32).mean(axis=2).round().astype(np.int64)
    histogram = np.bincount(luminance[rough], minlength=256)
    peak = int(np.argmax(histogram))
    return max(AUTO_THRESHOLD_FLOOR, peak - AUTO_THRESHOLD_DROP)


def fill_holes(mask: np.ndarray) -> np.ndarray:
    """把前景里"与画面边界不连通"的背景洞填成前景。

    真实白地毯有织物纹理,阈值掩码会破洞;不填掉的话最大连通域是一张"渔网",
    四角算法在洞边上挑角,整个模板就废了。这里**只填洞、不扩边**:从边界出发
    标记所有"通到外面"的背景,剩下的就是洞。相比形态学闭运算,它不会把地毯和
    背景里的白色物体(比如门框饰条)桥接起来。

    实现:对**背景**做行程编码 + 并查集,与 `largest_component` 同一套思路。
    行程碰到图像左右边界、或所在行是首尾行,就视为"接地";与上一行重叠的
    背景行程归到同一组。并查集里任何"接地"的组之外的背景都是洞。
    """
    if mask.size == 0 or mask.all():
        return mask.copy()

    height, width = mask.shape
    background = ~mask
    parent: list[int] = []
    grounded: list[bool] = []
    runs: list[tuple[int, int, int]] = []  # (y, x_start, x_end)
    rows: list[list[int]] = []

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a: int, b: int) -> None:
        root_a, root_b = find(a), find(b)
        if root_a == root_b:
            return
        parent[root_b] = root_a
        grounded[root_a] = grounded[root_a] or grounded[root_b]

    for y in range(height):
        row = background[y]
        padded = np.concatenate(([False], row, [False]))
        edges = np.flatnonzero(padded[1:] != padded[:-1])
        current: list[int] = []
        for start, stop in zip(edges[0::2], edges[1::2]):
            parent.append(len(parent))
            # 碰到图像左右边界、或首尾行,这片背景直接通向画面外
            grounded.append(start == 0 or stop == width or y == 0 or y == height - 1)
            current.append(len(runs))
            runs.append((y, int(start), int(stop)))

        for index in current:
            _, start, stop = runs[index]
            for previous in rows[-1] if rows else []:
                _, p_start, p_stop = runs[previous]
                if start < p_stop and p_start < stop:
                    union(index, previous)
        rows.append(current)

    result = mask.copy()
    for index, (y, start, stop) in enumerate(runs):
        if not grounded[find(index)]:
            result[y, start:stop] = True
    return result


def largest_component(mask: np.ndarray) -> np.ndarray:
    """只保留最大的 (4-邻接) 连通区域,丢掉零散白点。

    用「行程 + 并查集」:每行把连续的前景压成一个 run,相邻行里有重叠的 run 归到
    同一组,最后取像素数最多的那组。线性复杂度,不依赖 scipy。
    """
    if mask.size == 0 or not mask.any():
        return mask.copy()

    height, width = mask.shape
    parent: list[int] = []
    # 每个 run 记成 (y, x_start, x_end),x_end 不含
    runs: list[tuple[int, int, int]] = []
    rows: list[list[int]] = []

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(a: int, b: int) -> None:
        root_a, root_b = find(a), find(b)
        if root_a != root_b:
            parent[root_b] = root_a

    for y in range(height):
        row = mask[y]
        # 相邻的 True 之间差值不为 1 的位置就是 run 的边界
        padded = np.concatenate(([False], row, [False]))
        edges = np.flatnonzero(padded[1:] != padded[:-1])
        current: list[int] = []
        for start, stop in zip(edges[0::2], edges[1::2]):
            parent.append(len(parent))
            current.append(len(runs))
            runs.append((y, int(start), int(stop)))

        # 与上一行重叠的 run 合并
        for index in current:
            _, start, stop = runs[index]
            for previous in rows[-1] if rows else []:
                _, p_start, p_stop = runs[previous]
                if start < p_stop and p_start < stop:
                    union(index, previous)
        rows.append(current)

    # 统计每组的总像素数,取最大的
    sizes: dict[int, int] = {}
    for index, (_, start, stop) in enumerate(runs):
        root = find(index)
        sizes[root] = sizes.get(root, 0) + (stop - start)
    biggest = max(sizes, key=lambda root: sizes[root])

    result = np.zeros_like(mask, dtype=bool)
    for index, (y, start, stop) in enumerate(runs):
        if find(index) == biggest:
            result[y, start:stop] = True
    return result


def find_rug_quad(mask: np.ndarray) -> list[tuple[int, int]]:
    """从掩码求地毯的四角,顺序固定 左上 → 右上 → 右下 → 左下。

    这个顺序是平台切片 JSON 里 `transform` 的约定;顺序错了图案会镜像或翻转,
    靠后面的预览图人工核对兜底。
    """
    points = np.argwhere(mask)  # (y, x)
    if points.size == 0:
        raise ImageQualityError("场景图里没有找到白色地毯区域,换一张纯白地毯的场景图")

    height, width = mask.shape
    area_ratio = len(points) / float(height * width)
    if area_ratio < MIN_RUG_AREA_RATIO:
        raise ImageQualityError(
            f"识别到的地毯区域太小(占 {area_ratio:.1%}),做模板没有意义;"
            "换一张地毯占比更大的场景图"
        )
    if area_ratio > MAX_RUG_AREA_RATIO:
        raise ImageQualityError(
            f"白色区域占满 {area_ratio:.1%} 的画面,没抠出地毯轮廓;"
            "多半是场景图本身太亮或阈值太高,换一张有明确墙地对比的图"
        )

    # points 是 (y, x),换成 (x, y) 更贴近平时说的坐标
    xy = points[:, ::-1].astype(np.float64)
    return _corner_points(xy)


def _corner_points(xy: np.ndarray) -> list[tuple[int, int]]:
    """从地毯像素点里挑出四角,返回顺序固定 左上 → 右上 → 右下 → 左下。

    主方案是「四方向极值」:x+y 最小=左上、x-y 最大=右上、x+y 最大=右下、
    x-y 最小=左下。对真实场景的地毯(接近轴对齐的圆角矩形/梯形)四个极值
    正好落在四个角上。

    对角放的菱形会让极值并列(左上和右上顶点的 x+y 相等),这时退回
    「一对对角 + 对角线两侧最远点」的老方案兜底。
    """
    corners = _extreme_corners(xy)
    if corners is not None:
        return corners
    return _diagonal_corners(xy)


def _extreme_corners(xy: np.ndarray) -> list[tuple[int, int]] | None:
    """四方向极值选角;四点挤在一起(菱形并列/太近)时返回 None 表示不适用。"""
    total = xy[:, 0] + xy[:, 1]
    diff = xy[:, 0] - xy[:, 1]
    candidates = [
        xy[int(np.argmin(total))],  # 左上
        xy[int(np.argmax(diff))],  # 右上
        xy[int(np.argmax(total))],  # 右下
        xy[int(np.argmin(diff))],  # 左下
    ]
    spread = float(np.sqrt(((xy - xy.mean(axis=0)) ** 2).sum(axis=1)).max())
    # 两两间距至少要达到整体散布的 1/4,否则算"并列",极值法不适用
    for i in range(4):
        for j in range(i + 1, 4):
            distance = float(np.linalg.norm(candidates[i] - candidates[j]))
            if distance < spread * 0.25:
                return None
    return [(int(round(p[0])), int(round(p[1]))) for p in candidates]


def _diagonal_corners(xy: np.ndarray) -> list[tuple[int, int]]:
    """兜底方案:一对对角 + 对角线两侧最远点(对菱形也成立)。"""
    center = xy.mean(axis=0)
    # 离重心最远的点算一个角,它对面最远的点算对角
    distances = np.sum((xy - center) ** 2, axis=1)
    first = xy[int(np.argmax(distances))]
    far = np.sum((xy - first) ** 2, axis=1)
    opposite = xy[int(np.argmax(far))]

    # 对角线上方的点和下方的点各取最远,得到另外两个角
    axis = opposite - first
    rel = xy - first
    cross = axis[0] * rel[:, 1] - axis[1] * rel[:, 0]
    second = xy[int(np.argmax(cross))]
    fourth = xy[int(np.argmin(cross))]

    ring = _order_clockwise([first, second, opposite, fourth])
    return [(int(round(x)), int(round(y))) for x, y in ring]


def _order_clockwise(quad: list[np.ndarray]) -> list[np.ndarray]:
    """把四个角排成顺时针环,并从左上角起头。

    图像坐标里 y 轴向下,所以 atan2 角度递增的方向看上去就是顺时针(左→上→右→下
    那种反向的)。排完再转到"最靠左上"的角当起点:x+y 最小;菱形上会有并列,
    用 x 小的那个兜底。
    """
    center = np.mean(quad, axis=0)
    ordered = sorted(
        quad,
        key=lambda point: float(
            np.arctan2(point[1] - center[1], point[0] - center[0])
        ),
    )
    start = min(range(len(ordered)), key=lambda i: (ordered[i][0] + ordered[i][1], ordered[i][0]))
    return ordered[start:] + ordered[:start]
