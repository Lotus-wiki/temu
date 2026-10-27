"""切片 JSON 的结构必须与平台真实样本一致,否则上传后渲染不出来。

样本来自公开 OSS(只读):
`v2/mockup/template-parse-json/2026/10/23/6c6f5596-ce21-4396-8b79-9d152e502d13.json`
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from temu_pod.slice_json import build_slice_json, fill_asset_ids
from temu_pod.slices import SliceAsset

_FIXTURES = Path(__file__).parent / "fixtures"


def _sample() -> dict:
    return json.loads((_FIXTURES / "slice_parse_json.golden.json").read_text(encoding="utf-8"))


def _assets() -> list[SliceAsset]:
    """五个资产只关心 fieldName/kind,图随便给张 1×1。"""
    blank = Image.new("RGBA", (1, 1))
    return [
        SliceAsset("preview_01", "preview", blank),
        SliceAsset("layer_01_001", "layer", blank),
        SliceAsset("layer_01_002", "layer", blank),
        SliceAsset("mask_01_01", "mask", blank),
        SliceAsset("layer_01_003", "layer", blank),
    ]


def _built(quad=None) -> dict:
    quad = quad or [(5, 429), (833, 429), (833, 772), (5, 772)]
    return build_slice_json(_assets(), quad, 800)


def test_top_level_keys_match_the_platform_sample():
    assert set(_built()) == set(_sample())


def test_layer_field_names_match_the_platform_sample():
    """字段名对不上,平台就找不到对应资产。"""
    built, sample = _built(), _sample()

    assert [layer["type"] for layer in built["layers"]] == [
        layer["type"] for layer in sample["layers"]
    ]
    assert [layer["field"] for layer in built["layers"] if layer["type"] == "image"] == [
        layer["field"] for layer in sample["layers"] if layer["type"] == "image"
    ]


def test_image_layers_use_the_same_keys_as_the_sample():
    sample_keys = {frozenset(layer) for layer in _sample()["layers"] if layer["type"] == "image"}
    built_keys = {frozenset(layer) for layer in _built()["layers"] if layer["type"] == "image"}

    assert built_keys == sample_keys


def test_layers_are_ordered_bottom_to_top_with_replace_in_the_middle():
    """顺序错了图案会被背景盖住(层从底往顶画)。"""
    layers = _built()["layers"]

    assert [layer["type"] for layer in layers] == [
        "image",
        "image",
        "replace",
        "image",
    ]
    assert layers[0]["field"] == "layer_01_001"  # 背景在最底
    assert layers[-1]["field"] == "layer_01_003"  # 阴影在最顶


def test_replace_layer_carries_transform_in_platform_order():
    """transform 是 8 个数,顺序 左上/右上/右下/左下,与 quad 一致。"""
    replace = next(layer for layer in _built()["layers"] if layer["type"] == "replace")

    assert replace["transform"] == [5, 429, 833, 429, 833, 772, 5, 772]
    assert replace["slot"] == "A"
    assert replace["patternField"] == "pattern"
    assert replace["maskField"] == "mask_01_01"
    assert replace["fit"] == "distort"


def test_replace_layer_uses_the_same_required_keys_as_the_sample():
    """样本里 replace 层有一批扩展字段;这里只保证必需字段都存在,不抄到纯属推导的值。"""
    sample = next(layer for layer in _sample()["layers"] if layer["type"] == "replace")
    built = next(layer for layer in _built()["layers"] if layer["type"] == "replace")

    # 这些是渲染必需项;真实样本里的 sourceDescriptor/placedLayer* 是从 PSD 推出来的,
    # 本地没有 PSD 图层,不能凭空编造
    required = {"type", "name", "slot", "patternField", "maskField", "fit", "transform"}
    assert required <= set(sample)
    assert required <= set(built)


def test_replace_layer_declares_the_pattern_source_size():
    """`sourceWidth/sourceHeight` 决定平台走不走四角透视,不能省。

    实测(套图测试):replace 层缺这两个字段时,渲染器忽略 `transform`,改成把图案
    整张拉到画布尺寸再按蒙版裁;补上以后才按 transform 的四角摆放。两个数值本身不
    影响几何(1920×1280 与 1000×1000 声明的输出低通后只差 0.3),所以这里要求
    填图案的真实像素尺寸。
    """
    replace = next(
        layer
        for layer in build_slice_json(
            _assets(),
            [(5, 429), (833, 429), (833, 772), (5, 772)],
            800,
            pattern_size=(1920, 1280),
        )["layers"]
        if layer["type"] == "replace"
    )

    assert (replace["sourceWidth"], replace["sourceHeight"]) == (1920, 1280)
    # 两个字段都必须"存在",写成 null 平台照样退化成铺满画布(实测)
    assert replace["sourceWidth"] is not None
    assert replace["sourceHeight"] is not None


def test_replace_layer_source_size_falls_back_to_the_canvas():
    """不知道图案尺寸时也要给出合法数值:字段必须在,几何靠 transform,值只影响采样粒度。"""
    replace = next(layer for layer in _built()["layers"] if layer["type"] == "replace")

    assert (replace["sourceWidth"], replace["sourceHeight"]) == (800, 800)


def test_slots_match_the_replace_layer():
    built = _built()
    replace = next(layer for layer in built["layers"] if layer["type"] == "replace")
    slot = built["slots"][0]

    assert slot["key"] == replace["name"]
    assert slot["slot"] == replace["slot"]
    assert slot["patternField"] == replace["patternField"]
    assert slot["maskField"] == replace["maskField"]
    assert slot["fit"] == replace["fit"]


def test_assets_carry_kind_and_field_name_but_no_ids_before_upload():
    built = _built()

    assert {entry["kind"] for entry in built["assets"]} == {"preview", "layer", "mask"}
    for entry in built["assets"]:
        assert entry["fieldName"]
        assert entry["filename"] == f"{entry['fieldName']}.png"
        assert entry["fileId"] is None
        assert entry["objectKey"] is None


def test_fill_asset_ids_writes_upload_results_by_field_name():
    built = _built()
    fill_asset_ids(
        built,
        {
            "layer_01_001": (11, "v2/mockup/template-asset/a.png"),
            "mask_01_01": (22, "v2/mockup/template-asset/b.png"),
        },
    )
    by_name = {entry["fieldName"]: entry for entry in built["assets"]}

    assert by_name["layer_01_001"]["fileId"] == 11
    assert by_name["layer_01_001"]["objectKey"] == "v2/mockup/template-asset/a.png"
    assert by_name["mask_01_01"]["fileId"] == 22
    assert by_name["layer_01_002"]["fileId"] is None  # 没上传的不动


def test_preview_field_points_at_the_preview_asset():
    built = _built()
    preview = next(entry for entry in built["assets"] if entry["kind"] == "preview")

    assert built["previewField"] == preview["fieldName"]


def test_build_slice_json_rejects_bad_input():
    with pytest.raises(ValueError, match="4 个点"):
        build_slice_json(_assets(), [(0, 0), (1, 1), (2, 2)], 800)
    with pytest.raises(ValueError, match="预览图"):
        build_slice_json([a for a in _assets() if a.kind != "preview"], [(0, 0)] * 4, 800)
    with pytest.raises(ValueError, match="蒙版"):
        build_slice_json([a for a in _assets() if a.kind != "mask"], [(0, 0)] * 4, 800)
