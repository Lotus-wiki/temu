"""切片 JSON 组装:把本地资产拼成平台渲染引擎读的那份 sliceParseJson。

结构以公开 OSS 上的真实样本 `tests/fixtures/slice_parse_json.golden.json` 为准
(`v2/mockup/template-parse-json/2026/10/23/6c6f5596-…json`,已核实)。关键约束:
- `layers[]` 按**从底到顶**排列;
- `type:"image"` 的 `field` 指向 `assets[]` 里 kind=layer 的 fieldName;
- `type:"replace"` 的 `transform` 是 8 个数,角序 左上/右上/右下/左下,像素坐标;
- `assets[]` 里 fileId/objectKey 要等上传完才有,组装时留空由建模板步骤回填。

`sourceWidth/sourceHeight` 不是可选装饰。实测(套图测试接口):replace 层没有这
两个字段时,渲染器**不读 `transform`**,而是把图案整张拉到 800×800 画布再按
`mask_01_01` 裁剪;补上以后才按四角透视摆放图案。两个值本身不改变几何(1920×1280
和 1000×1000 声明的输出低通后差 0.3,可视为同一张图),只影响采样分辨率,所以
这里填图案实际像素尺寸。
"""

from __future__ import annotations

from typing import Sequence

from temu_pod.slices import SliceAsset

# 真实样本里 replace 层的模式值:图案直接拉伸贴合到四边形
DEFAULT_FIT = "distort"
DEFAULT_BLEND_MODE = "normal"
DEFAULT_OPACITY = 1

# 掩码资产在切片 JSON 里被 replace 层引用的字段名
MASK_FIELD = "mask_01_01"
PATTERN_FIELD = "pattern"
SLOT_KEY = "A"


def build_slice_json(
    assets: Sequence[SliceAsset],
    quad: Sequence[tuple[float, float]],
    size: int,
    *,
    index: int = 1,
    name: str = "组1",
    pattern_size: tuple[int, int] | None = None,
) -> dict:
    """产出一份与真实样本结构一致的切片 JSON。

    `quad` 用切片坐标系(即 `size×size` 画布上的像素坐标)。`assets[]` 里的
    fileId/objectKey 先留空,上传完成后由 `fill_asset_ids` 回填。

    `pattern_size` 是图案的原始像素尺寸,写进 replace 层的
    `sourceWidth/sourceHeight`。**这两个字段决定了平台走不走四角透视**:缺了它们
    平台会把图案铺满整张画布,`transform` 被忽略。不知道尺寸时退化成画布边长,
    几何不变、只是采样精度差一点。
    """
    if len(quad) != 4:
        raise ValueError("切片四角必须是 4 个点")

    layer_fields = [asset.field_name for asset in assets if asset.kind == "layer"]
    preview_fields = [asset.field_name for asset in assets if asset.kind == "preview"]
    if len(preview_fields) != 1:
        raise ValueError(f"切片必须有且只有一张预览图,实际 {len(preview_fields)} 张")
    if MASK_FIELD not in {asset.field_name for asset in assets}:
        raise ValueError(f"切片缺少蒙版资产 {MASK_FIELD}")
    # 真实样本是"背景、底层、replace、顶层":replace 夹在底层和顶层之间
    if len(layer_fields) < 2:
        raise ValueError("切片至少要有背景层和底层")

    transform = [int(round(value)) for point in quad for value in point]
    source_width, source_height = pattern_size or (size, size)
    replace_layer = {
        "type": "replace",
        "name": f"换图{index}-1",
        "slot": SLOT_KEY,
        "patternField": PATTERN_FIELD,
        "maskField": MASK_FIELD,
        "fit": DEFAULT_FIT,
        "blendMode": DEFAULT_BLEND_MODE,
        "opacity": DEFAULT_OPACITY,
        "fillOpacity": DEFAULT_OPACITY,
        "sourceWidth": int(source_width),
        "sourceHeight": int(source_height),
        "transform": transform,
        "sourceTransform": transform,
        "clipping": True,
    }

    ordered_layers: list[dict] = []
    ordered_layers.append(_image_layer(layer_fields[0]))
    ordered_layers.append(_image_layer(layer_fields[1]))
    ordered_layers.append(replace_layer)
    for field_name in layer_fields[2:]:
        ordered_layers.append(_image_layer(field_name))

    return {
        "index": index,
        "name": name,
        "width": size,
        "height": size,
        "needMockup": True,
        "layers": ordered_layers,
        "previewField": preview_fields[0],
        "overlayBlendMode": DEFAULT_BLEND_MODE,
        "overlayOpacity": DEFAULT_OPACITY,
        "slots": [
            {
                "key": replace_layer["name"],
                "slot": SLOT_KEY,
                "patternField": PATTERN_FIELD,
                "maskField": MASK_FIELD,
                "fit": DEFAULT_FIT,
            }
        ],
        "assets": [_asset_entry(asset) for asset in assets],
        "warnings": [],
    }


def fill_asset_ids(slice_json: dict, uploaded: dict[str, tuple[int, str]]) -> dict:
    """上传完成后回填 fileId/objectKey。`uploaded` 是 fieldName → (fileId, objectKey)。"""
    for entry in slice_json.get("assets", []):
        field_name = entry.get("fieldName")
        if field_name in uploaded:
            file_id, object_key = uploaded[field_name]
            entry["fileId"] = file_id
            entry["objectKey"] = object_key
    return slice_json


def _image_layer(field_name: str) -> dict:
    return {
        "type": "image",
        "name": field_name,
        "field": field_name,
        "blendMode": DEFAULT_BLEND_MODE,
        "opacity": DEFAULT_OPACITY,
        "clipping": False,
    }


def _asset_entry(asset: SliceAsset) -> dict:
    return {
        "kind": asset.kind,
        "fieldName": asset.field_name,
        "filename": asset.filename,
        "fileId": None,
        "objectKey": None,
    }
