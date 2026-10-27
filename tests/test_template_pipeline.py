"""`upload_template` 的上传编排:哪张资产用哪个 sceneCode、fileId 怎么回填。

真实平台按 sceneCode 找切片预览图,五张切片全传成 ASSET 时会回
「切片预览图文件不存在或未上传完成」并整单拒掉。这条约束没有别的测试守着,
所以单独测一遍请求序列。
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from temu_pod.cn_client import CnClient
from temu_pod.models import Tokens
from temu_pod.slices import SliceAsset
from temu_pod.template_pipeline import BuiltTemplate, build_local_template, upload_template


def _assets() -> tuple[SliceAsset, ...]:
    rgb = Image.new("RGB", (800, 800), (255, 255, 255))
    return (
        SliceAsset("preview_01", "preview", rgb.convert("RGBA")),
        SliceAsset("layer_01_001", "layer", rgb.convert("RGBA")),
        SliceAsset("layer_01_002", "layer", rgb.convert("RGBA")),
        SliceAsset("mask_01_01", "mask", rgb.convert("RGBA")),
        SliceAsset("layer_01_003", "layer", rgb.convert("RGBA")),
    )


def _built(tmp_path: Path) -> BuiltTemplate:
    assets = _assets()
    (tmp_path / "template.psd").write_bytes(b"8BPS")
    (tmp_path / "mockup_template_cover.png").write_bytes(b"png")
    slice_json = {
        "index": 1,
        "name": "组1",
        "width": 800,
        "height": 800,
        "needMockup": True,
        "layers": [],
        "previewField": "preview_01",
        "overlayBlendMode": "normal",
        "overlayOpacity": 1,
        "slots": [],
        "assets": [
            {"kind": a.kind, "fieldName": a.field_name, "filename": a.filename}
            for a in assets
        ],
        "warnings": [],
    }
    return BuiltTemplate(
        directory=tmp_path,
        assets=assets,
        slice_json=slice_json,
        quad=[(0, 0), (799, 0), (799, 799), (0, 799)],
        preview=assets[0],
    )


def _handler(records: list[dict]):
    counter = {"next": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        is_oss = request.url.host == "oss.example"
        body = json.loads(request.content) if request.content and not is_oss else None
        if not is_oss:
            records.append({"path": request.url.path, "body": body})
        if request.url.path.endswith("/common/file/upload-tokens"):
            data = []
            for item in body["files"]:
                counter["next"] += 1
                serial = counter["next"]
                data.append(
                    {
                        "uploadUrl": f"https://oss.example/{serial}",
                        "objectKey": f"v2/asset/{serial}",
                        "fileId": 1000 + serial,
                    }
                )
            return httpx.Response(200, json={"code": 0, "data": data})
        if is_oss:
            return httpx.Response(200)
        if request.url.path.endswith("/common/file/confirms"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {"fileId": i["fileId"], "objectKey": i["objectKey"]}
                        for i in body["files"]
                    ],
                },
            )
        if request.url.path.endswith("/merchant/mockup-templates"):
            return httpx.Response(200, json={"code": 0, "data": {"templateId": 9}})
        raise AssertionError(f"未预期的请求 {request.method} {request.url}")

    return handler


def _client(records) -> CnClient:
    return CnClient(
        http=httpx.Client(transport=httpx.MockTransport(_handler(records))),
        tokens=Tokens(access_token="t0", refresh_token="r0"),
    )


def test_preview_asset_uploads_under_the_preview_scene_code(tmp_path):
    """切片预览图必须用 MOCKUP_TEMPLATE_PREVIEW,其余四张用 ASSET。

    平台按 sceneCode 认「切片预览图」;全传成 ASSET 会被拒单(实测报
    「切片预览图文件不存在或未上传完成」)。
    """
    records: list[dict] = []
    upload_template(_client(records), _built(tmp_path), "测试模板")

    token_requests = [
        r for r in records if r["path"].endswith("/common/file/upload-tokens")
    ]
    # 同一个 sceneCode 会有多批(封面和切片预览图都用 PREVIEW),要合并而不是覆盖
    by_code: dict[str, list[str]] = {}
    for request in token_requests:
        for item in request["body"]["files"]:
            by_code.setdefault(item["sceneCode"], []).append(item["fileName"])

    # 切片预览图和模板封面都属于 PREVIEW,但分两批上传
    assert by_code["MOCKUP_TEMPLATE_PREVIEW"] == [
        "preview_01.png",
        "mockup_template_cover.png",
    ]
    assert set(by_code["MOCKUP_TEMPLATE_ASSET"]) == {
        "layer_01_001.png",
        "layer_01_002.png",
        "mask_01_01.png",
        "layer_01_003.png",
    }
    assert by_code["MOCKUP_TEMPLATE_PARSE_JSON"] == ["slice_01.json"]
    assert by_code["MOCKUP_TEMPLATE_PSD"] == ["template.psd"]


def test_slice_json_assets_get_the_ids_from_their_own_upload(tmp_path):
    """预览图和普通资产分两批传,fileId 必须按 fieldName 回填,不能按顺序硬对。"""
    records: list[dict] = []
    built = _built(tmp_path)
    upload_template(_client(records), built, "测试模板")

    create = next(
        r for r in records if r["path"].endswith("/merchant/mockup-templates")
    )
    slice_parse = create["body"]["files"][0]["slices"][0]["sliceParseJson"]
    ids = {a["fieldName"]: a["fileId"] for a in slice_parse["assets"]}

    # 上传序列:preview 先传(1001),其余随后;预览图的 fileId 必须落在自己那批
    assert ids["preview_01"] == 1001
    assert len(set(ids.values())) == 5  # 五张各自拿到不同的 fileId
    assert all(value > 1001 for name, value in ids.items() if name != "preview_01")
    # 切片的 previewFileId 必须就是 preview_01 那张
    assert create["body"]["files"][0]["slices"][0]["previewFileId"] == ids["preview_01"]


def test_template_preview_is_the_cover_and_slice_preview_is_the_render(tmp_path):
    """模板级 previewFileId 指封面,切片级 previewFileId 指预览渲染图,两者不同。

    平台用前者当模板列表里的缩略图,后者才是「这个切片渲染出来长什么样」。
    混用会让模板列表和切片预览显示同一张图。
    """
    records: list[dict] = []
    built = _built(tmp_path)
    upload_template(_client(records), built, "测试模板")

    cover_request = next(
        r
        for r in records
        if r["path"].endswith("/common/file/upload-tokens")
        and [f["fileName"] for f in r["body"]["files"]] == ["mockup_template_cover.png"]
    )
    cover_index = 0
    confirms = [
        r for r in records if r["path"].endswith("/common/file/confirms")
    ]
    # 文件名 → fileId,按 confirms 回显的顺序拼出来
    by_name: dict[str, int] = {}
    for confirm in confirms:
        for item in confirm["body"]["files"]:
            by_name.setdefault(item["fileName"], item["fileId"])

    create = next(
        r for r in records if r["path"].endswith("/merchant/mockup-templates")
    )
    slice_entry = create["body"]["files"][0]["slices"][0]
    slice_parse = slice_entry["sliceParseJson"]
    preview_asset = next(
        a for a in slice_parse["assets"] if a["fieldName"] == "preview_01"
    )

    assert cover_request  # 封面单独传过
    assert create["body"]["previewFileId"] == by_name["mockup_template_cover.png"]
    assert slice_entry["previewFileId"] == preview_asset["fileId"]
    assert create["body"]["previewFileId"] != slice_entry["previewFileId"]


def test_slice_json_declares_the_real_pattern_size(tmp_path):
    """图案尺寸要落到 replace 层的 `sourceWidth/sourceHeight`。

    平台缺这两个字段时**不读 transform**,改成把图案整张铺满画布再按蒙版裁
    (套图测试实测:毯面内平均色差 44.5 → 8.5)。填真实像素尺寸还会让平台按
    原分辨率重采样,所以不能一律写 800×800。
    """
    # 深色墙面 + 中间一块白地毯,否则质量闸会说"没抠出轮廓"
    array = np.full((600, 900, 3), 120, dtype=np.uint8)
    array[200:400, 250:650] = 255
    scene_path = tmp_path / "scene.png"
    Image.fromarray(array).save(scene_path)
    pattern_path = tmp_path / "pattern.png"
    Image.new("RGB", (1920, 1280), (200, 180, 150)).save(pattern_path)

    built = build_local_template(
        scene_path, pattern_path, "s1", tmp_path / "out", threshold=240
    )
    replace = next(layer for layer in built.slice_json["layers"] if layer["type"] == "replace")

    assert (replace["sourceWidth"], replace["sourceHeight"]) == (1920, 1280)
    assert len(replace["transform"]) == 8
    # 明暗层仍然是最后一层:replace 必须在它下面,否则图案把滚边明暗盖掉
    assert built.slice_json["layers"][-1]["field"] == "layer_01_003"
