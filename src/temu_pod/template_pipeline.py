"""套图模板构建编排:一张场景图 → 本地资产目录 →(可选)平台模板。

默认只做本地部分(dry-run):产出切片 PNG、切片 JSON、预览图和占位 PSD,让人先
肉眼看预览图。只有显式 `upload=True` 才调平台写接口 —— 这和发布链路的纪律一致。

纪律:
- 上传前先把全部资产算完、写好;中途失败不会留下半个模板;
- 建模板成功与否只报一次,失败**不重试**(templateName 不是幂等键,重试可能建出重复模板)。
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from temu_pod.cn_client import CnClient
from temu_pod.config import TEMPLATE_SLICE_SIZE
from temu_pod.imaging import (
    DEFAULT_WHITE_THRESHOLD,
    auto_threshold,
    expand_rug_mask,
    fill_holes,
    find_rug_quad,
    largest_component,
    load_rgb,
    measure_border_width,
    smooth_mask,
    white_mask,
)
from temu_pod.psd import minimal_psd
from temu_pod.slice_json import build_slice_json, fill_asset_ids
from temu_pod.slices import SliceAsset, build_slice
from temu_pod.template_build import TemplatePart, TemplatePlan, create_template

# 这几个 sceneCode 与平台前端完全一致,改动会让 upload-tokens 校验失败
SCENE_PSD = "MOCKUP_TEMPLATE_PSD"
SCENE_PREVIEW = "MOCKUP_TEMPLATE_PREVIEW"
SCENE_ASSET = "MOCKUP_TEMPLATE_ASSET"
SCENE_PARSE_JSON = "MOCKUP_TEMPLATE_PARSE_JSON"
BIZ_TYPE = "MOCKUP_TEMPLATE"

_PSD_NAME = "template.psd"
_COVER_NAME = "mockup_template_cover.png"


@dataclass(frozen=True)
class BuiltTemplate:
    """dry-run 的产物:资产目录 + 待上传的素材。"""

    directory: Path
    assets: tuple[SliceAsset, ...]
    slice_json: dict
    quad: list[tuple[int, int]]
    preview: SliceAsset


def build_local_template(
    scene_path: Path,
    pattern_path: Path | None,
    name: str,
    output_dir: Path,
    *,
    size: int = TEMPLATE_SLICE_SIZE,
    threshold: int | None = None,
    progress: Callable[[str], None] | None = None,
) -> BuiltTemplate:
    """把场景图做成一套本地资产,写到 `output_dir`。不联网。"""
    notify = progress or (lambda _message: None)

    notify("识别地毯区域")
    rgb = load_rgb(scene_path)
    # 阈值:用户显式给的优先;否则按场景图自适应(真实地毯亮度常卡在默认阈值线上,
    # 会把地毯边缘咬掉一块)。掩码先填洞(织物纹理造成的破洞)再做最大连通域。
    if threshold is not None:
        effective = threshold
    else:
        effective = auto_threshold(rgb)
        if effective != DEFAULT_WHITE_THRESHOLD:
            notify(f"自动阈值 {effective}(默认 {DEFAULT_WHITE_THRESHOLD} 会咬掉地毯边缘)")
    mask = largest_component(fill_holes(white_mask(rgb, threshold=effective)))
    # 白阈值抠出的边界带织物绒边的毛刺,先磨平再求四角/做切片,否则放大后是一排台阶
    mask = smooth_mask(mask, radius=2)
    # 纯白掩码止于滚边的受光面,滚边靠外那半圈和接触阴影都在掩码外面。
    # 量出的 border 只到**滚边外沿**——再往外是投在地上的阴影,不能算产品。
    border = measure_border_width(rgb, mask)
    if border:
        notify(f"检测到包边 {border}px:图案铺满到滚边外沿,滚边保留原图明暗")
    # 四角求在**产品轮廓**(毯面 + 滚边)上:图案铺满毯面时要保证四边形把毯面整个包住
    quad = find_rug_quad(expand_rug_mask(mask, border) if border else mask)

    notify("合成切片资产")
    pattern = load_rgb(pattern_path) if pattern_path is not None else None
    assets = build_slice(
        rgb, mask, quad, size=size, pattern=pattern, border_width=border or None
    )

    # 四角要换算到切片坐标,切片 JSON 里的 transform 用的是切片像素
    height, width = rgb.shape[0], rgb.shape[1]
    scale_x = size / float(width)
    scale_y = size / float(height)
    slice_quad = [(x * scale_x, y * scale_y) for x, y in quad]
    # 图案原始尺寸要写进 replace 层:少了 sourceWidth/sourceHeight,平台会把图案
    # 铺满整张画布而不是按四角摆放(套图测试实测)
    pattern_size = (int(pattern.shape[1]), int(pattern.shape[0])) if pattern is not None else None
    slice_json = build_slice_json(
        assets, slice_quad, size, index=1, name=name, pattern_size=pattern_size
    )

    notify("写出资产目录")
    output_dir.mkdir(parents=True, exist_ok=True)
    for asset in assets:
        asset.image.save(output_dir / asset.filename)
    (output_dir / "slice_01.json").write_text(
        json.dumps(slice_json, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (output_dir / _PSD_NAME).write_bytes(minimal_psd(size, size, layer_count=1))
    cover = _cover_asset(assets)
    cover.image.save(output_dir / _COVER_NAME)

    notify(f"完成: {output_dir}")
    return BuiltTemplate(
        directory=output_dir,
        assets=tuple(assets),
        slice_json=slice_json,
        quad=quad,
        preview=_preview_asset(assets),
    )


def upload_template(
    client: CnClient,
    built: BuiltTemplate,
    name: str,
    *,
    usage_type: str = "CAROUSEL",
    progress: Callable[[str], None] | None = None,
) -> dict:
    """上传资产并创建模板。**写操作**:调用方必须先确认。

    顺序:切片资产 → 切片 JSON → PSD → 封面 → 建模板。PSD 先传是因为它决定
    `psdWidth/psdHeight`;切片 JSON 里的 fileId 在上传结果出来后回填。
    """
    notify = progress or (lambda _message: None)

    # 切片预览图必须走 MOCKUP_TEMPLATE_PREVIEW,其余切片资产走 MOCKUP_TEMPLATE_ASSET
    # (前端 oh() 的取法)。五张全传成 ASSET 时平台报「切片预览图文件不存在或未上传
    # 完成」——它按 sceneCode 去找预览图,找不到就整单拒掉。
    notify("上传切片资产")
    by_field: dict[str, tuple[int, str]] = {}
    for scene_code, assets in (
        (SCENE_PREVIEW, [a for a in built.assets if a.kind == "preview"]),
        (SCENE_ASSET, [a for a in built.assets if a.kind != "preview"]),
    ):
        if not assets:
            continue
        results = client.upload_files(
            [
                {
                    "name": asset.filename,
                    "content": _png_bytes(asset),
                    "content_type": "image/png",
                }
                for asset in assets
            ],
            scene_code=scene_code,
            biz_type=BIZ_TYPE,
        )
        for asset, result in zip(assets, results):
            by_field[asset.field_name] = (result["fileId"], result["objectKey"])
    fill_asset_ids(built.slice_json, by_field)

    notify("上传切片 JSON")
    slice_json_bytes = json.dumps(built.slice_json, ensure_ascii=False).encode("utf-8")
    json_upload = client.upload_files(
        [
            {
                "name": "slice_01.json",
                "content": slice_json_bytes,
                "content_type": "application/json",
            }
        ],
        scene_code=SCENE_PARSE_JSON,
        biz_type=BIZ_TYPE,
    )[0]

    notify("上传 PSD")
    psd_bytes = (built.directory / _PSD_NAME).read_bytes()
    psd_upload = client.upload_files(
        [{"name": _PSD_NAME, "content": psd_bytes, "content_type": "application/octet-stream"}],
        scene_code=SCENE_PSD,
        biz_type=BIZ_TYPE,
    )[0]

    notify("上传模板封面")
    cover_upload = client.upload_files(
        [
            {
                "name": _COVER_NAME,
                "content": (built.directory / _COVER_NAME).read_bytes(),
                "content_type": "image/png",
            }
        ],
        scene_code=SCENE_PREVIEW,
        biz_type=BIZ_TYPE,
    )[0]

    preview_field = built.slice_json["previewField"]
    preview_id, _ = by_field[preview_field]

    notify("创建模板")
    plan = TemplatePlan(
        name=name,
        preview_file_id=cover_upload["fileId"],
        preview_object_key=cover_upload["objectKey"],
        parts=(
            TemplatePart(
                usage_type=usage_type,
                psd_filename=_PSD_NAME,
                psd_width=TEMPLATE_SLICE_SIZE,
                psd_height=TEMPLATE_SLICE_SIZE,
                psd_file_id=psd_upload["fileId"],
                psd_object_key=psd_upload["objectKey"],
                preview_file_id=cover_upload["fileId"],
                preview_object_key=cover_upload["objectKey"],
                slices=(
                    {
                        "sliceIndex": built.slice_json["index"],
                        "sliceName": built.slice_json["name"],
                        "sliceWidth": built.slice_json["width"],
                        "sliceHeight": built.slice_json["height"],
                        "needMockup": built.slice_json["needMockup"],
                        "sliceParseJsonFileId": json_upload["fileId"],
                        "sliceParseJsonObjectKey": json_upload["objectKey"],
                        "previewFileId": preview_id,
                        "previewObjectKey": by_field[preview_field][1],
                        "sliceParseJson": built.slice_json,
                    },
                ),
            ),
        ),
    )
    return create_template(client, plan)


def _png_bytes(asset: SliceAsset) -> bytes:
    import io

    buffer = io.BytesIO()
    asset.image.save(buffer, format="PNG")
    return buffer.getvalue()


def _preview_asset(assets: tuple[SliceAsset, ...] | list[SliceAsset]) -> SliceAsset:
    return next(asset for asset in assets if asset.kind == "preview")


def _cover_asset(assets: tuple[SliceAsset, ...] | list[SliceAsset]) -> SliceAsset:
    """模板封面用预览图转 RGB:封面只要给人看,带 alpha 反而可能被平台当透明图处理。"""
    preview = _preview_asset(assets)
    return SliceAsset(preview.field_name, "cover", preview.image.convert("RGB"))
