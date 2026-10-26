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

    不用"x+y 极值"那类写法:斜放成菱形的方地毯会在同一条等值线上出现两个角,
    取极值会挑到同一个点,退回退化成外接矩形。这里改走「一对对角 + 对角线两侧
    最远点」:近矩形/梯形的地毯上这一步正好落在四个真实角上。
    """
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
