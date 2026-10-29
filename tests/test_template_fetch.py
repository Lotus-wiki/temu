"""系统套图模板下载 → 传回自己模板库。

下载只碰公共 OSS,不能带 token;回传要按前端 `vm()` 的契约走两个 sceneCode,
并且 PSD 是本地造的(平台不给原始 PSD)。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from temu_pod.template_fetch import (
    DownloadedTemplate,
    download_template,
    list_system_templates,
    slugify,
    upload_downloaded_template,
)
from tests.helpers import make_client

OSS = "https://taojin-prod-public-assets.oss-cn-hangzhou.aliyuncs.com"

_SLICE_JSON = {
    "index": 1,
    "name": "组 1",
    "width": 800,
    "height": 800,
    "needMockup": True,
    "layers": [
        {"type": "image", "name": "layer_01_001", "field": "layer_01_001"},
        {"type": "image", "name": "layer_01_002", "field": "layer_01_002"},
        {
            "type": "replace",
            "name": "换图1-1",
            "slot": "A",
            "patternField": "pattern",
            "maskField": "mask_01_01",
        },
        {"type": "image", "name": "layer_01_003", "field": "layer_01_003"},
    ],
    "previewField": "preview_01",
    "overlayBlendMode": "normal",
    "overlayOpacity": 1,
    "slots": [],
    "assets": [
        {"kind": "preview", "fieldName": "preview_01", "objectKey": "k/preview_01.png"},
        {"kind": "layer", "fieldName": "layer_01_001", "objectKey": "k/layer_01_001.png"},
        {"kind": "mask", "fieldName": "mask_01_01", "objectKey": "k/mask_01_01.png"},
        {"kind": "layer", "fieldName": "layer_01_003", "objectKey": "k/layer_01_003.png"},
    ],
    "warnings": [],
}

_TEMPLATE = {
    "templateId": 2257,
    "templateName": "矩形法兰绒地垫（更新版）",
    "previewUrl": f"{OSS}/v2/mockup/template-preview/cover.png",
    "previewObjectKey": "v2/mockup/template-preview/cover.png",
    "carousel": {
        "psdFileId": 3353,
        "previewUrl": f"{OSS}/v2/mockup/template-preview/carousel.png",
        "previewObjectKey": "v2/mockup/template-preview/carousel.png",
        "sliceCount": 1,
        "slices": [
            {
                "sliceIndex": 1,
                "sliceName": "组 1",
                "previewUrl": f"{OSS}/v2/mockup/template-preview/4108.png",
                "previewObjectKey": "v2/mockup/template-preview/4108.png",
                "sliceParseJsonObjectKey": "v2/mockup/template-parse-json/4108.json",
                "needMockup": True,
            }
        ],
    },
    "skuPreview": None,
}


def _oss(method: str, url: str) -> bytes:
    """公共 OSS 的假响应:按 objectKey 返回 JSON 或 PNG 字节。"""
    key = str(url).replace(f"{OSS}/", "", 1)
    if key.endswith(".json"):
        return json.dumps(_SLICE_JSON).encode("utf-8")
    return b"\x89PNG\r\n\x1a\n" + key.encode("utf-8")


def test_list_system_templates_reads_the_admin_endpoint():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["usage"] = request.url.params.get("usageType")
        return httpx.Response(200, json={"code": 0, "data": [_TEMPLATE]})

    templates = list_system_templates(make_client(handler))

    assert seen["path"] == "/api/admin/mockup-templates/options"
    assert seen["usage"] == "CAROUSEL"
    assert templates[0]["templateId"] == 2257


def test_download_writes_every_slice_asset_and_a_manifest(tmp_path):
    seen_urls: list[str] = []

    def handler(request):
        seen_urls.append(str(request.url))
        return httpx.Response(200, content=_oss(request.method, str(request.url)))

    downloaded = download_template(
        _TEMPLATE, tmp_path / "t", http=httpx.Client(transport=httpx.MockTransport(handler))
    )

    assert downloaded.template_id == 2257
    assert downloaded.slice_count("CAROUSEL") == 1
    assert downloaded.slice_count("SKU_PREVIEW") == 0
    assert (tmp_path / "t" / "mockup_template_cover.png").is_file()
    slice_dir = tmp_path / "t" / "carousel" / "slice_01"
    for name in ("slice_01.json", "preview_01.png", "layer_01_001.png", "mask_01_01.png"):
        assert (slice_dir / name).is_file(), name

    manifest = json.loads((tmp_path / "t" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["templateId"] == 2257
    preview_asset = manifest["parts"][0]["slices"][0]["assets"]["preview_01"]
    assert preview_asset["objectKey"] == "k/preview_01.png"
    assert len(preview_asset["sha256"]) == 64
    # 下载是公共 OSS 的 GET,不能带任何平台 token
    assert seen_urls and all(url.startswith(OSS) for url in seen_urls)


def test_download_does_not_refetch_files_that_already_exist(tmp_path):
    calls: list[str] = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, content=_oss(request.method, str(request.url)))

    def run() -> None:
        download_template(
            _TEMPLATE,
            tmp_path / "t",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )

    run()
    first = len(calls)
    run()
    assert len(calls) == first, "第二次应该全部命中本地文件,不再请求 OSS"


def test_download_sends_no_authorization_header(tmp_path):
    headers: list[dict] = []

    def handler(request):
        headers.append(dict(request.headers))
        return httpx.Response(200, content=_oss(request.method, str(request.url)))

    download_template(
        _TEMPLATE, tmp_path / "t", http=httpx.Client(transport=httpx.MockTransport(handler))
    )

    assert headers and all("authorization" not in {k.lower() for k in h} for h in headers)


def _upload_handler(seen: dict):
    """假平台:记录每次上传与建模板请求体。"""

    def handler(request):
        path = request.url.path
        if path == "/api/common/file/upload-tokens":
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "uploadUrl": f"{OSS}/put/{item['fileName']}",
                            "objectKey": f"v2/mockup/{item['fileName']}",
                            "fileId": 1000 + index,
                            "headers": {},
                        }
                        for index, item in enumerate(body["files"])
                    ],
                },
            )
        if path == "/api/common/file/confirms":
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {"fileId": item["fileId"], "objectKey": item["objectKey"]}
                        for item in body["files"]
                    ],
                },
            )
        if path.startswith("/put/"):
            return httpx.Response(200)
        if path == "/api/merchant/mockup-templates":
            seen["create"] = json.loads(request.content)
            return httpx.Response(200, json={"code": 0, "data": {}})
        raise AssertionError(f"没预料到的请求: {request.method} {path}")

    return handler


def _downloaded(tmp_path: Path) -> DownloadedTemplate:
    def handler(request):
        return httpx.Response(200, content=_oss(request.method, str(request.url)))

    return download_template(
        _TEMPLATE, tmp_path / "t", http=httpx.Client(transport=httpx.MockTransport(handler))
    )


def test_upload_splits_slice_assets_across_scene_codes(tmp_path):
    """预览图必须走 MOCKUP_TEMPLATE_PREVIEW,其余资产走 ASSET(前端 oh())。"""
    seen = {"scenes": {}}

    def handler(request):
        if request.url.path == "/api/common/file/upload-tokens":
            body = json.loads(request.content)
            scene = body["files"][0]["sceneCode"]
            seen["scenes"].setdefault(scene, []).extend(
                item["fileName"] for item in body["files"]
            )
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "uploadUrl": f"{OSS}/put/{item['fileName']}",
                            "objectKey": f"v2/mockup/{item['fileName']}",
                            "fileId": 1000 + index,
                            "headers": {},
                        }
                        for index, item in enumerate(body["files"])
                    ],
                },
            )
        return _upload_handler(seen)(request)

    upload_downloaded_template(
        make_client(handler), _downloaded(tmp_path), name="我的地垫模板"
    )

    assert seen["scenes"]["MOCKUP_TEMPLATE_PREVIEW"][0] == "slice_01_preview_01.png"
    assert "slice_01_preview_01.png" not in seen["scenes"]["MOCKUP_TEMPLATE_ASSET"]
    assert set(seen["scenes"]["MOCKUP_TEMPLATE_ASSET"]) >= {
        "slice_01_layer_01_001.png",
        "slice_01_mask_01_01.png",
    }


def test_upload_sends_one_file_entry_per_part_with_sorted_slices(tmp_path):
    seen: dict = {}
    handler = _upload_handler(seen)

    upload_downloaded_template(make_client(handler), _downloaded(tmp_path))

    payload = seen["create"]
    assert payload["templateName"] == "矩形法兰绒地垫（更新版）"
    assert len(payload["files"]) == 1
    entry = payload["files"][0]
    assert entry["usageType"] == "CAROUSEL"
    assert entry["originalFileName"].endswith(".psd")
    # PSD 是本地造的:平台没给原始 PSD,只给了 fileId
    assert entry["psdWidth"] == 800 and entry["psdHeight"] == 800
    # 切片 JSON 里的资产要换成这次上传的 fileId/objectKey
    slice_entry = entry["slices"][0]
    assert slice_entry["sliceParseJsonFileId"] is not None
    assert slice_entry["sliceParseJsonObjectKey"].startswith("v2/mockup/")


def test_upload_drops_the_source_file_ids_from_the_platform(tmp_path):
    """下载来的切片 JSON 里 fileId 是系统模板的;回传必须换成本次上传的,不能照抄。"""
    seen: dict = {}
    upload_downloaded_template(make_client(_upload_handler(seen)), _downloaded(tmp_path))

    slice_json = seen["create"]["files"][0]["slices"][0]["sliceParseJson"]
    keys = {asset["fieldName"]: asset["objectKey"] for asset in slice_json["assets"]}
    assert keys["preview_01"] == "v2/mockup/slice_01_preview_01.png"
    assert keys["layer_01_001"] == "v2/mockup/slice_01_layer_01_001.png"


def test_download_requires_an_object_key(tmp_path):
    broken = json.loads(json.dumps(_TEMPLATE))
    broken["carousel"]["slices"][0]["sliceParseJsonObjectKey"] = ""

    def handler(request):
        return httpx.Response(200, content=_oss(request.method, str(request.url)))

    with pytest.raises(Exception, match="objectKey"):
        download_template(
            broken,
            tmp_path / "t",
            http=httpx.Client(transport=httpx.MockTransport(handler)),
        )


def test_slugify_keeps_the_id_prefix():
    assert slugify(2257, "矩形法兰绒地垫（更新版）") == "2257_矩形法兰绒地垫（更新版）"
    assert slugify(1, "a/b c") == "1_a_b_c"
