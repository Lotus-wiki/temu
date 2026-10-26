"""自建套图模板:组装创建请求体 + 调平台接口。

请求体契约来自前端 `mockupTemplateUpload-DxdX8_KN.js`(只读分析)。这里只负责
「已经上传好的资产 ID」→ 一次 `POST /merchant/mockup-templates`;上传与渲染在
`template_pipeline.py` 里编排。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Sequence

from temu_pod.cn_client import CnClient

# 平台前端对 CAROUSEL 切片的最小边长(No=800)与必须 1:1 的硬限制
MIN_CAROUSEL_SLICE = 800

_USAGE_TYPES = ("CAROUSEL", "SKU_PREVIEW")


@dataclass(frozen=True)
class TemplatePlan:
    """一次建模板所需的全部已上传资产 ID。字段名与平台请求体一一对应。"""

    name: str
    usage_type: str
    psd_filename: str
    psd_width: int
    psd_height: int
    psd_file_id: int
    psd_object_key: str
    preview_file_id: int
    preview_object_key: str
    slices: Sequence[dict] = field(default_factory=tuple)


def build_template_payload(plan: TemplatePlan) -> dict:
    """按平台契约组装 `POST /merchant/mockup-templates` 的请求体。"""
    if not plan.name.strip():
        raise ValueError("模板名称不能为空")
    if plan.usage_type not in _USAGE_TYPES:
        raise ValueError(f"usageType 只能是 {_USAGE_TYPES},收到 {plan.usage_type!r}")
    if not plan.slices:
        raise ValueError("模板至少要有一个切片")
    for item in plan.slices:
        _validate_slice(item, plan.usage_type)

    return {
        "templateName": plan.name.strip(),
        "previewFileId": plan.preview_file_id,
        "previewObjectKey": plan.preview_object_key,
        "files": [
            {
                "usageType": plan.usage_type,
                "fileId": plan.psd_file_id,
                "objectKey": plan.psd_object_key,
                "originalFileName": plan.psd_filename,
                "psdWidth": plan.psd_width,
                "psdHeight": plan.psd_height,
                "previewFileId": plan.preview_file_id,
                "previewObjectKey": plan.preview_object_key,
                "slices": [
                    _slice_entry(item)
                    for item in sorted(plan.slices, key=lambda s: s["sliceIndex"])
                ],
            }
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
