"""自建套图模板:本地组装请求体 + 调平台创建接口。"""

from __future__ import annotations

import json

import httpx
import pytest

from temu_pod.cn_client import AuthRequired, CnClient
from temu_pod.models import Tokens
from temu_pod.template_build import (
    TemplatePart,
    TemplatePlan,
    build_template_payload,
    create_template,
)


def _slice_json(index=1, name="组1") -> dict:
    return {
        "index": index,
        "name": name,
        "width": 800,
        "height": 800,
        "needMockup": True,
        "layers": [],
        "previewField": "preview_01",
        "overlayBlendMode": "normal",
        "overlayOpacity": 1,
        "slots": [],
        "assets": [],
        "warnings": [],
    }


def _slice(**overrides) -> dict:
    base = {
        "sliceIndex": 1,
        "sliceName": "组1",
        "sliceWidth": 800,
        "sliceHeight": 800,
        "needMockup": True,
        "sliceParseJsonFileId": 21,
        "sliceParseJsonObjectKey": "v2/mockup/template-parse-json/c.json",
        "previewFileId": 22,
        "previewObjectKey": "v2/mockup/template-preview/d.png",
        "sliceParseJson": _slice_json(),
    }
    base.update(overrides)
    return base


def _part(**overrides) -> TemplatePart:
    base = dict(
        usage_type="CAROUSEL",
        psd_filename="template.psd",
        psd_width=800,
        psd_height=800,
        psd_file_id=11,
        psd_object_key="v2/mockup/template-psd/a.psd",
        preview_file_id=12,
        preview_object_key="v2/mockup/template-preview/b.png",
        slices=(_slice(),),
    )
    base.update(overrides)
    return TemplatePart(**base)


def _plan(**overrides) -> TemplatePlan:
    base = dict(
        name="测试模板",
        preview_file_id=12,
        preview_object_key="v2/mockup/template-preview/b.png",
        parts=(_part(),),
    )
    base.update(overrides)
    return TemplatePlan(**base)


def test_payload_matches_the_platform_contract():
    payload = build_template_payload(_plan())

    assert set(payload) == {
        "templateName",
        "previewFileId",
        "previewObjectKey",
        "files",
    }
    assert payload["templateName"] == "测试模板"
    assert payload["previewFileId"] == 12

    file_entry = payload["files"][0]
    assert set(file_entry) == {
        "usageType",
        "fileId",
        "objectKey",
        "originalFileName",
        "psdWidth",
        "psdHeight",
        "previewFileId",
        "previewObjectKey",
        "slices",
    }
    assert file_entry["usageType"] == "CAROUSEL"
    assert file_entry["originalFileName"] == "template.psd"

    slice_entry = file_entry["slices"][0]
    assert set(slice_entry) == {
        "sliceIndex",
        "sliceName",
        "sliceWidth",
        "sliceHeight",
        "needMockup",
        "sliceParseJsonFileId",
        "sliceParseJsonObjectKey",
        "previewFileId",
        "previewObjectKey",
        "sliceParseJson",
    }


def test_carousel_slices_must_be_square_and_at_least_800():
    """前端对 CAROUSEL 硬性要求 1:1 且边长 ≥800;本地提前拦,别等平台拒。"""
    with pytest.raises(ValueError, match="1:1"):
        build_template_payload(
            _plan(parts=(_part(slices=(_slice(sliceWidth=1200, sliceHeight=800),)),))
        )
    with pytest.raises(ValueError, match="800"):
        build_template_payload(
            _plan(parts=(_part(slices=(_slice(sliceWidth=600, sliceHeight=600),)),))
        )


def test_sku_preview_slices_have_no_size_restriction():
    """SKU_PREVIEW 不受 1:1/800 约束(前端 Hd() 只校验 CAROUSEL)。"""
    payload = build_template_payload(
        _plan(
            parts=(
                _part(
                    usage_type="SKU_PREVIEW",
                    slices=(_slice(sliceWidth=600, sliceHeight=400),),
                ),
            )
        )
    )

    assert payload["files"][0]["slices"][0]["sliceWidth"] == 600


def test_payload_carries_both_carousel_and_sku_preview_parts():
    """一个模板可以同时带轮播图与 SKU 预览图两份 PSD(前端 vm() 的 files 数组)。"""
    payload = build_template_payload(
        _plan(
            parts=(
                _part(),
                _part(
                    usage_type="SKU_PREVIEW",
                    psd_filename="sku.psd",
                    psd_width=750,
                    psd_height=750,
                    psd_file_id=31,
                    psd_object_key="v2/mockup/template-psd/s.psd",
                    preview_file_id=32,
                    preview_object_key="v2/mockup/template-preview/s.png",
                    slices=(_slice(sliceWidth=750, sliceHeight=750),),
                ),
            )
        )
    )

    assert [item["usageType"] for item in payload["files"]] == ["CAROUSEL", "SKU_PREVIEW"]
    assert [item["originalFileName"] for item in payload["files"]] == [
        "template.psd",
        "sku.psd",
    ]
    # 部件预览图与模板封面各归各位,不能串
    assert payload["previewFileId"] == 12
    assert payload["files"][1]["previewFileId"] == 32


def test_payload_rejects_duplicate_usage_types():
    with pytest.raises(ValueError, match="重复"):
        build_template_payload(_plan(parts=(_part(), _part())))


def test_payload_requires_at_least_one_part():
    with pytest.raises(ValueError, match="部件"):
        build_template_payload(_plan(parts=()))


def test_payload_requires_at_least_one_slice():
    with pytest.raises(ValueError, match="切片"):
        build_template_payload(_plan(parts=(_part(slices=()),)))


def test_payload_requires_a_name():
    with pytest.raises(ValueError, match="名称"):
        build_template_payload(_plan(name="   "))


def _client(handler, *, tokens=True):
    return CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens(access_token="t0", refresh_token="r0") if tokens else None,
    )


def test_create_template_posts_to_the_merchant_endpoint():
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": {"templateId": 999}})

    result = create_template(_client(handler), _plan())

    assert seen["method"] == "POST"
    assert seen["path"] == "/api/merchant/mockup-templates"
    assert seen["body"]["templateName"] == "测试模板"
    assert result == {"templateId": 999}


def test_create_template_requires_login():
    """建模板是写操作,没登录要在本地就拦下。"""
    with pytest.raises(AuthRequired):
        create_template(_client(lambda request: httpx.Response(500), tokens=False), _plan())
