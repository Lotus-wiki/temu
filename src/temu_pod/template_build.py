"""自建套图模板:组装创建请求体 + 调平台接口。

请求体契约来自前端 `mockupTemplateUpload-DxdX8_KN.js`(只读分析)。这里只负责
「已经上传好的资产 ID」→ 一次 `POST /merchant/mockup-templates`;上传与渲染在
`template_pipeline.py` / `template_fetch.py` 里编排。

一个模板由一到两个**部件**组成:轮播图(CAROUSEL)一份 PSD、SKU 预览图
(SKU_PREVIEW)一份 PSD,各自带一组切片。前端 `vm()` 提交时 `files` 数组里就是
按部件一项一项放,所以这里也用 `TemplatePart` 表达,不再把它压成单切片。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from temu_pod.cn_client import CnClient

# 平台前端对 CAROUSEL 切片的最小边长(No=800)与必须 1:1 的硬限制
MIN_CAROUSEL_SLICE = 800

_USAGE_TYPES = ("CAROUSEL", "SKU_PREVIEW")


@dataclass(frozen=True)
class TemplatePart:
    """模板的一个部件:一份 PSD + 它的全部切片。字段名与请求体 `files[]` 对应。

    `preview_file_id/object_key` 是这份 PSD 整图解析出来的预览(前端 `oh()` 里的
    `e.parsed.preview`),不是模板封面;模板封面在 `TemplatePlan` 上。
    """

    usage_type: str
    psd_filename: str
    psd_width: int
    psd_height: int
    psd_file_id: int
    psd_object_key: str
    preview_file_id: int | None = None
    preview_object_key: str | None = None
    slices: Sequence[dict] = field(default_factory=tuple)


@dataclass(frozen=True)
class TemplatePlan:
    """一次建模板所需的全部已上传资产 ID。"""

    name: str
    preview_file_id: int
    preview_object_key: str
    parts: Sequence[TemplatePart] = field(default_factory=tuple)


def build_template_payload(plan: TemplatePlan) -> dict:
    """按平台契约组装 `POST /merchant/mockup-templates` 的请求体。"""
    if not plan.name.strip():
        raise ValueError("模板名称不能为空")
    if not plan.parts:
        raise ValueError("模板至少要有一个部件(轮播图或 SKU 预览图)")

    seen: set[str] = set()
    for part in plan.parts:
        if part.usage_type not in _USAGE_TYPES:
            raise ValueError(
                f"usageType 只能是 {_USAGE_TYPES},收到 {part.usage_type!r}"
            )
        if part.usage_type in seen:
            raise ValueError(f"usageType {part.usage_type} 重复,一个模板里只能有一份")
        seen.add(part.usage_type)
        if not part.slices:
            raise ValueError(f"{part.usage_type} 至少要有一个切片")
        for item in part.slices:
            _validate_slice(item, part.usage_type)

    return {
        "templateName": plan.name.strip(),
        "previewFileId": plan.preview_file_id,
        "previewObjectKey": plan.preview_object_key,
        "files": [_file_entry(part) for part in plan.parts],
    }


def _file_entry(part: TemplatePart) -> dict:
    return {
        "usageType": part.usage_type,
        "fileId": part.psd_file_id,
        "objectKey": part.psd_object_key,
        "originalFileName": part.psd_filename,
        "psdWidth": part.psd_width,
        "psdHeight": part.psd_height,
        "previewFileId": part.preview_file_id,
        "previewObjectKey": part.preview_object_key,
        "slices": [
            _slice_entry(item)
            for item in sorted(part.slices, key=lambda s: s["sliceIndex"])
        ],
    }


def _validate_slice(item: dict, usage_type: str) -> None:
    width, height = item.get("sliceWidth"), item.get("sliceHeight")
    if not isinstance(width, int) or not isinstance(height, int):
        raise ValueError(f"切片 {item.get('sliceName')} 缺少宽高")
    if usage_type != "CAROUSEL":
        return
    # 前端 Hd() 只校验 CAROUSEL:1:1 且每边 ≥800,不满足直接拦在上传之前
    if width != height:
        raise ValueError(
            f"切片 {item.get('sliceName')} 是 {width}x{height},CAROUSEL 蒙版模板必须 1:1"
        )
    if width < MIN_CAROUSEL_SLICE:
        raise ValueError(
            f"切片 {item.get('sliceName')} 边长 {width} 小于 {MIN_CAROUSEL_SLICE},"
            "平台会拒绝;把场景图放大到至少 800×800"
        )


def _slice_entry(item: dict) -> dict:
    return {
        "sliceIndex": item["sliceIndex"],
        "sliceName": item.get("sliceName") or f"切片 {item['sliceIndex']}",
        "sliceWidth": item["sliceWidth"],
        "sliceHeight": item["sliceHeight"],
        "needMockup": bool(item.get("needMockup", True)),
        "sliceParseJsonFileId": item.get("sliceParseJsonFileId"),
        "sliceParseJsonObjectKey": item.get("sliceParseJsonObjectKey"),
        "previewFileId": item.get("previewFileId"),
        "previewObjectKey": item.get("previewObjectKey"),
        "sliceParseJson": item.get("sliceParseJson") or {},
    }


def create_template(client: CnClient, plan: TemplatePlan) -> dict:
    """创建模板。这是**写操作**,调用前须由调用方把关(CLI 的 --upload)。"""
    payload = build_template_payload(plan)
    data = client.request("POST", "/merchant/mockup-templates", json=payload)
    return data if isinstance(data, dict) else {}
