"""最小合法 PSD 生成器。

平台只把 PSD 当存档,真正参与渲染的是切片资产 + 切片 JSON;但 `upload-tokens`
会校验扩展名,所以本地必须产出一个 `.psd` 文件。这里按 Adobe 的 8BPS 规范拼出
「文件头 + 色彩模式数据 + 图像资源 + 图层掩码信息 + 图像数据」,图层用空图层占位。

格式参考:Adobe Photoshop File Format Specification(8BPS Version 1)。
"""

from __future__ import annotations

import struct

# PSD 规范上限:宽高都在 1..30000;超过 30000 平台也不接受
MAX_DIMENSION = 30000

# 8BPS 版本 1 = PSD(版本 2 是 PSB,用 8 字节长度字段,这里不做)
_PSD_VERSION = 1
# 色彩模式 3 = RGB
_COLOR_MODE_RGB = 3
# 每个通道 8 位
_DEPTH_8 = 8


def minimal_psd(width: int, height: int, layer_count: int = 1) -> bytes:
    """产出宽高为 `width`×`height`、含 `layer_count` 个空图层的最小 PSD 字节。"""
    if not (1 <= width <= MAX_DIMENSION) or not (1 <= height <= MAX_DIMENSION):
        raise ValueError(f"PSD 宽高必须在 1..{MAX_DIMENSION} 之间,收到 {width}x{height}")
    if layer_count < 1:
        raise ValueError("PSD 至少要有一个图层,否则平台解析会报错")

    header = struct.pack(
        ">4sH6sHIIHH",
        b"8BPS",
        _PSD_VERSION,
        b"\x00" * 6,
        3,  # 3 个通道:RGB
        height,
        width,
        _DEPTH_8,
        _COLOR_MODE_RGB,
    )
    color_mode_data = struct.pack(">I", 0)  # 本模式不需要额外的色彩模式数据
    image_resources = struct.pack(">I", 0)  # 无图像资源(不做缩略图)
    layer_info = _layer_info(width, height, layer_count)
    image_data = _image_data(width, height)

    return b"".join([header, color_mode_data, image_resources, layer_info, image_data])


def _layer_info(width: int, height: int, layer_count: int) -> bytes:
    """图层与蒙版信息段。空图层:通道数为 0、边界整幅、像素数据为空。"""
    layer_records: list[bytes] = []
    for index in range(layer_count):
        # 图层名以 4 字节长度 + 名字 + 填充到 4 的倍数(Pascal 字符串,补到 4)
        name = f"layer_{index + 1:03d}".encode("ascii")
        padded = 1 + len(name)
        padded += (4 - padded % 4) % 4
        layer_records.append(
            b"".join(
                [
                    struct.pack(">iiii", 0, 0, height, width),  # top,left,bottom,right
                    struct.pack(">H", 0),  # 通道数:空图层不带通道
                    _blend_signature(),
                    struct.pack(">BBBBB", 255, 0, 0, 0, 0),  # opacity,clipping,flags,filler
                    struct.pack(">H", 0),  # 额外数据长度(简化:不写蒙版/混合范围)
                    struct.pack(">B", len(name)) + name,
                    b"\x00" * (padded - 1 - len(name)),
                ]
            )
        )

    channel_data = b"".join(
        struct.pack(">H", 0) for _ in range(layer_count)  # 每层的合并通道数据为空
    )
    layer_count_field = struct.pack(">h", layer_count)
    layers = b"".join(layer_records)
    payload = b"".join(
        [
            layer_count_field,
            layers,
            channel_data,
            struct.pack(">I", 0),  # 全局图层蒙版信息:无
        ]
    )
    # 打包成"4 字节长度 + 4 字节 0 + 数据",数据补齐到偶数
    padded = payload + (b"\x00" if len(payload) % 2 else b"")
    return struct.pack(">I", len(padded) + 4) + struct.pack(">I", 0) + padded


def _blend_signature() -> bytes:
    """混合模式签名:8BPS 固定 '8BIM' + 'norm'。"""
    return b"8BIM" + b"norm"


def _image_data(width: int, height: int) -> bytes:
    """合并图像数据。压缩方式 0(原始)+ 三通道全 0 = 全黑,占位够用。"""
    return struct.pack(">H", 0) + b"\x00" * (width * height * 3)
