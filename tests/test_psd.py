"""最小 PSD 占位:平台按扩展名校验,按结构解析,所以文件必须是合法 8BPS。"""

from __future__ import annotations

import io
import struct

import pytest
from PIL import Image

from temu_pod.psd import MAX_DIMENSION, minimal_psd


def _read_header(data: bytes) -> dict:
    """按 8BPS 规范读文件头:Pillow 不读 PSD 写,这里直接按字节解。"""
    (
        signature,
        version,
        _reserved,
        channels,
        height,
        width,
        depth,
        color_mode,
    ) = struct.unpack(">4sH6sHIIHH", data[:26])
    return {
        "signature": signature,
        "version": version,
        "channels": channels,
        "height": height,
        "width": width,
        "depth": depth,
        "color_mode": color_mode,
    }


def test_header_is_a_valid_8bps_file():
    header = _read_header(minimal_psd(800, 600))

    assert header["signature"] == b"8BPS"
    assert header["version"] == 1
    assert header["channels"] == 3
    assert header["depth"] == 8
    assert header["color_mode"] == 3  # RGB


def test_header_carries_the_requested_size():
    header = _read_header(minimal_psd(1024, 768))

    assert header["width"] == 1024
    assert header["height"] == 768


def test_image_data_section_is_sized_from_the_dimensions():
    """图像数据段是文件末尾的 (2 + w*h*3) 字节,长度错了平台解析会错位。"""
    width, height = 64, 48
    data = minimal_psd(width, height)

    image_data = data[-(2 + width * height * 3) :]
    assert struct.unpack(">H", image_data[:2])[0] == 0  # 压缩方式 0 = 原始
    assert image_data[2:] == b"\x00" * (width * height * 3)


def test_layers_are_declared_in_the_layer_info():
    """图层数写在图层信息段里;平台读这个数决定怎么建模板图层。"""
    data = minimal_psd(32, 32, layer_count=3)
    # 文件头 26 + 色彩模式 4 + 图像资源 4 = 34,之后是图层与蒙版信息段
    layer_info_length = struct.unpack(">I", data[34:38])[0]
    assert layer_info_length > 0
    payload = data[38 : 38 + layer_info_length]
    layer_count = struct.unpack(">h", payload[4:6])[0]
    assert layer_count == 3


def test_rejects_out_of_range_dimensions():
    with pytest.raises(ValueError, match="宽高"):
        minimal_psd(0, 100)
    with pytest.raises(ValueError, match="宽高"):
        minimal_psd(MAX_DIMENSION + 1, 100)
    with pytest.raises(ValueError, match="图层"):
        minimal_psd(100, 100, layer_count=0)


def test_pillow_can_open_the_generated_psd():
    """兜底校验:用第三方解析器打开,确认不是"我们自己觉得自己对"。"""
    image = Image.open(io.BytesIO(minimal_psd(120, 90)))

    assert image.format == "PSD"
    assert image.size == (120, 90)
