"""场景图 → 地毯掩码 → 四角坐标。

第一版走纯白阈值:按用户拍板的方案,场景图是"纯白无图案的地毯 + 墙面/地板",
白色像素就是地毯区域。优点是零模型、可复现、结果能人工核对;代价是对渐变
或带阴影的场景不友好——这类图会被下面的质量闸直接拒掉,而不是悄悄产废模板。
"""

from __future__ import annotations

import numpy as np

from PIL import Image, ImageFilter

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
    # 四角必须**外接**:地毯是圆角的,极值点落在圆角的切点上,连出来的四边形
    # 是内接的,四条直边都往毯心缩(实测一张圆角地垫有 14% 毯面在四边形外)。
    # 图案只铺到四边形为止,那一圈毯面就铺不到图案——成品像凭空多了一圈包边。
    return _straighten(_boundary_pixels(mask), _corner_points(xy), xy.mean(axis=0))


def expand_rug_mask(mask: np.ndarray, border_width: int) -> np.ndarray:
    """把地毯轮廓向外扩一圈,扩到滚边外沿。

    纯白阈值的掩码止于滚边受光面;滚边靠外的那半圈受光滚落下来,亮度过不了
    阈值,落在掩码外面。那半圈是产品自己的立体侧面,不并进来,成品会比照片里
    的地毯小一圈。**注意只扩到滚边外沿**:再往外是地毯投在地面上的阴影,
    不是产品,并进去成品就会像被刀切过。
    """
    if border_width <= 0:
        return mask.copy()
    # 背景像素到最近地毯像素的距离;离地毯不超过 border_width 的背景并入地毯
    return mask | (distance_to_background(~mask) <= border_width)


def inset_rug_mask(mask: np.ndarray, border_width: int) -> np.ndarray:
    """把地毯轮廓向内收一圈,收出毯面(滚边内侧那条线)。

    图案只铺毯面,滚边留给白底和上面那层明暗——这正是贴花地垫的做法:印刷
    区域四周留一圈本色包边。
    """
    if border_width <= 0:
        return mask.copy()
    return mask & (distance_to_background(mask) > border_width)


def distance_to_background(mask: np.ndarray) -> np.ndarray:
    """每个前景像素到最近背景像素的欧氏距离;背景像素本身返回 0。

    两遍扫描的 chamfer 距离变换:正向扫左上/上/右上,反向扫右下/下/左下,
    对角步长取 √2。对腐蚀/膨胀用途来说精度足够,而且不需要 scipy。

    顺序扫描没法用 `np.minimum` 表达"当前值依赖刚更新过的邻居",所以按行做
    前向/后向传播,行内再用前缀/后缀最小值一次算完。
    """
    mask = mask.astype(bool)
    if mask.size == 0:
        return np.zeros(mask.shape, dtype=np.float64)
    height, width = mask.shape
    diagonal = float(2 ** 0.5)
    distance = np.where(mask, np.inf, 0.0)
    columns = np.arange(width, dtype=np.float64)

    def forward(row: np.ndarray) -> np.ndarray:
        # 行内递推 d[x] = min(d[x], d[x-1] + 1) 等价于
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


def smooth_mask(mask: np.ndarray, radius: int = 2) -> np.ndarray:
    """磨掉掩码边界的锯齿和绒边毛刺,不改整体形状。

    白阈值抠出的边界会贴着织物绒边的明暗抖动,单像素进进出出;放大成切片后
    就是一排肉眼可见的台阶。用盒式模糊再按 0.5 重新二值化,等价于一次
    "多数表决":半径 2 能抹掉 ±1~2px 的毛刺,又不会把圆角啃成直角。
    """
    mask = mask.astype(bool)
    if mask.size == 0 or radius <= 0:
        return mask.copy()
    image = Image.fromarray(mask.astype(np.uint8) * 255, mode="L")
    blurred = image.filter(ImageFilter.BoxBlur(radius))
    return np.asarray(blurred) > 127


def measure_border_width(rgb: np.ndarray, mask: np.ndarray) -> int:
    """量地毯包边(滚边)的宽度,单位是场景图原图像素;量不出来返回 0。

    真实场景里的地毯是立体包边的:从毯面往里到外,依次是「亮的滚边受光面 →
    紧贴地面的暗槽(接触阴影)→ 地板」。掩码止于纯白毯面,滚边和暗槽都在掩码
    **外面**,所以要往毯外扫。

    返回的是**毯面边界到滚边外沿**(明暗跳变最剧烈处)的像素数。再往外是接触
    阴影,那是地面上的投影,不属于产品——把它并进轮廓,成品就会像被刀切过,
    滚边和投影一起消失。

    剖面起点用每一列/行**自己的**掩码边缘,不能用全局包围盒:地毯是圆角四边形,
    全局 top 那一行只在少数几列成立,其余列会全部落空。
    """
    height, width = mask.shape
    ys, xs = np.nonzero(mask)
    if len(ys) == 0:
        return 0
    top, bottom = int(ys.min()), int(ys.max())
    left, right = int(xs.min()), int(xs.max())

    luminance = rgb.astype(np.float32).mean(axis=2)
    # 毯面基准亮度取掩码内部的 75 分位,避开织物纹理的暗点
    base = float(np.percentile(luminance[mask], 75))
    if base <= 0:
        return 0

    widths: list[int] = []

    # 上下两条边:竖直剖面向毯外扫
    for x in _middle_samples(left, right):
        column = np.nonzero(mask[:, x])[0]
        if len(column) == 0:
            continue
        widths.append(_scan_outside_groove(luminance, x, int(column[0]), -1, base))
        widths.append(_scan_outside_groove(luminance, x, int(column[-1]), 1, base))

    # 左右两条边:水平剖面向毯外扫
    for y in _middle_samples(top, bottom):
        row = np.nonzero(mask[y, :])[0]
        if len(row) == 0:
            continue
        widths.append(_scan_outside_groove(luminance, y, int(row[0]), -1, base, axis=1))
        widths.append(_scan_outside_groove(luminance, y, int(row[-1]), 1, base, axis=1))

    found = [value for value in widths if value > 0]
    if not found:
        return 0
    # 用中位数:个别剖面可能扫到阴影或反光,不能让它带偏整体
    return int(round(float(np.median(found))))


def _scan_outside_groove(
    luminance: np.ndarray,
    fixed: int,
    edge: int,
    step: int,
    base: float,
    axis: int = 0,
    limit: int = 60,
) -> int:
    """从掩码边界往外扫,量出「掩码 → 滚边外沿」有多宽;量不出来返回 0。

    滚边外沿就是明暗变化最剧烈的那一像素:滚边受光面(亮度接近毯面)在里,
    接触阴影(亮度掉到毯面 45% 以下)在外。取**单步跳变最大**的位置,而不是
    「亮度恢复处」——后者会把整条投影也算进产品轮廓。

    一路都没暗下去(地毯直接贴地、没有暗槽)就返回 0。
    """
    height, width = luminance.shape
    dark_threshold = base * 0.45

    values: list[float] = []
    for offset in range(1, limit + 1):
        if axis == 0:
            y, x = edge + step * offset, fixed
        else:
            y, x = fixed, edge + step * offset
        if not (0 <= y < height and 0 <= x < width):
            break
        values.append(float(luminance[y, x]))

    best_jump = 0.0
    best_offset = 0
    for index in range(1, len(values)):
        drop = values[index - 1] - values[index]
        # 必须真的暗下去:滚边受光面 → 接触阴影,而不是纹理上的小起伏。
        # values[index] 在掩码外第 index+1 个像素,所以滚边最后一个像素是
        # 第 index 个 —— 外扩量就是 index。
        if drop > best_jump and values[index] < dark_threshold:
            best_jump = drop
            best_offset = index
    return best_offset



def _middle_samples(low: int, high: int, count: int = 9) -> list[int]:
    """在一条边的中段均匀取点,避开圆角。"""
    span = high - low
    if span <= 0:
        return []
    lo = low + span // 4
    hi = high - span // 4
    if hi <= lo:
        return [low + span // 2]
    return [int(round(lo + (hi - lo) * i / (count - 1))) for i in range(count)]


def _boundary_pixels(mask: np.ndarray) -> np.ndarray:
    """掩码的边界像素(四邻里有背景的那些),返回 (x, y) 坐标。

    贴着画面边缘的像素不算:它们是被画框裁出来的,不是地毯真实的边。
    """
    outside = np.zeros_like(mask)
    outside[1:, :] |= ~mask[:-1, :]
    outside[:-1, :] |= ~mask[1:, :]
    outside[:, 1:] |= ~mask[:, :-1]
    outside[:, :-1] |= ~mask[:, 1:]
    ys, xs = np.nonzero(mask & outside)
    height, width = mask.shape
    inside_frame = (xs > 0) & (xs < width - 1) & (ys > 0) & (ys < height - 1)
    return np.stack([xs[inside_frame], ys[inside_frame]], axis=1).astype(np.float64)


def _straighten(
    boundary: np.ndarray,
    corners: list[tuple[int, int]],
    center: np.ndarray,
) -> list[tuple[int, int]]:
    """把内接的四角换成地毯四条**直边**的交点,得到外接四边形。

    地毯的四条边是直的,只有四个角被裁成圆弧。极值法取的角落在圆弧的切点上,
    连出来的四边形是内接的;改由每条边的边界像素拟合一条直线(主成分方向),
    再把相邻直线求交,四角自然落到直边的交点上——四边形包住整张地毯,方向也
    和地毯的边对齐,图案不会被斜着拉伸。

    拟合不成立(边界点太少、两条边几乎平行)就原样返回粗四角,不硬凑。
    """
    rough = np.asarray(corners, dtype=np.float64)
    if len(boundary) < 16:
        return corners

    lines: list[tuple[np.ndarray, np.ndarray]] = []
    for index in range(4):
        first = rough[index]
        edge = rough[(index + 1) % 4] - first
        length = float(np.linalg.norm(edge))
        if length < 1.0:
            return corners
        direction = edge / length
        normal = np.array([direction[1], -direction[0]], dtype=np.float64)
        relative = boundary - first
        along = relative @ direction / length
        across = relative @ normal
        # 只取这条边中段、且贴着这条边的像素:四角是圆弧,边缘的点会把线拽弯
        tolerance = max(6.0, 0.06 * length)
        chosen = boundary[(along > 0.15) & (along < 0.85) & (np.abs(across) < tolerance)]
        if len(chosen) < max(8, int(length * 0.05)):
            return corners
        centroid = chosen.mean(axis=0)
        # 主成分方向就是这条直边的方向,比拿粗四角定的方向准得多
        _, _, components = np.linalg.svd(chosen - centroid, full_matrices=False)
        unit = components[0]
        outward = np.array([unit[1], -unit[0]], dtype=np.float64)
        if np.dot(outward, centroid - center) < 0:
            outward = -outward
        # 推到包住这条边上所有边界像素,再外扩 1px:透视变换在四边形边上做
        # 双线性采样,边正好压在边界像素中心时,毯边最外一圈会采样到图案补边,
        # 深色图案边上就会露出 1px 浅色描边。
        offset = float(np.max((chosen - centroid) @ outward)) + 1.0
        lines.append((centroid + outward * offset, unit))

    result: list[tuple[int, int]] = []
    for index in range(4):
        start, first_direction = lines[index - 1]
        second, second_direction = lines[index]
        denominator = (
            first_direction[0] * second_direction[1]
            - first_direction[1] * second_direction[0]
        )
        if abs(denominator) < 1e-9:
            return corners
        delta = second - start
        step = (
            delta[0] * second_direction[1] - delta[1] * second_direction[0]
        ) / denominator
        point = start + first_direction * step
        result.append((int(round(point[0])), int(round(point[1]))))
    return result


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
