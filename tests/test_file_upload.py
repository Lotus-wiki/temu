"""通用文件上传(common/file/*):upload-tokens → OSS PUT → confirms。

契约来自前端 `file-CucHYyG3.js` 与 `mockupTemplateUpload-DxdX8_KN.js`(只读分析):
批量 `fl=100`、并发 `Gd=10`、upload-tokens 返回顺序与入参一致。
"""

from __future__ import annotations

import json

import httpx
import pytest

from temu_pod.cn_client import CnClient, CnError
from temu_pod.models import Tokens


def make_client(handler, *, tokens=True):
    return CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens(access_token="t0", refresh_token="r0") if tokens else None,
    )


def _uploader_handler(records, *, confirm_override=None):
    """按 upload-tokens → PUT → confirms 的顺序应答,并记录每一步。"""

    def handler(request: httpx.Request) -> httpx.Response:
        is_oss = request.url.host == "oss.example"
        body = json.loads(request.content) if request.content and not is_oss else None
        records.append(
            {
                "method": request.method,
                "path": request.url.path,
                "host": request.url.host,
                "auth": request.headers.get("Authorization"),
                "body": body,
            }
        )
        if request.url.path.endswith("/common/file/upload-tokens"):
            files = body["files"]
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {
                            "uploadUrl": f"https://oss.example/{index}",
                            "objectKey": f"v2/mockup/template-asset/{index}.png",
                            "fileId": 100 + index,
                        }
                        for index, _ in enumerate(files)
                    ],
                },
            )
        if is_oss:
            return httpx.Response(200)
        if request.url.path.endswith("/common/file/confirms"):
            if confirm_override is not None:
                return confirm_override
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
        raise AssertionError(f"未预期的请求 {request.method} {request.url}")

    return handler


def _files(count=2):
    return [
        {
            "name": f"layer_{index}.png",
            "content": b"png-bytes",
            "content_type": "image/png",
            "scene_code": "MOCKUP_TEMPLATE_ASSET",
            "biz_type": "MOCKUP_TEMPLATE",
        }
        for index in range(count)
    ]


def test_upload_files_runs_the_three_steps_in_order():
    records = []
    client = make_client(_uploader_handler(records))

    result = client.upload_files(
        _files(2), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE"
    )

    paths = [record["path"] for record in records]
    # OSS PUT 是并发发出的,先后顺序不固定;只断言"入口在前、出口在后"
    assert paths[0] == "/api/common/file/upload-tokens"
    assert paths[-1] == "/api/common/file/confirms"
    assert sorted(paths[1:-1]) == ["/0", "/1"]
    assert result == [
        {"fileId": 100, "objectKey": "v2/mockup/template-asset/0.png"},
        {"fileId": 101, "objectKey": "v2/mockup/template-asset/1.png"},
    ]


def test_upload_tokens_payload_matches_the_platform_contract():
    records = []
    client = make_client(_uploader_handler(records))

    client.upload_files(_files(1), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE")

    body = records[0]["body"]
    assert body["files"][0]["sceneCode"] == "MOCKUP_TEMPLATE_ASSET"
    assert body["files"][0]["bizType"] == "MOCKUP_TEMPLATE"
    assert body["files"][0]["fileName"] == "layer_0.png"
    assert body["files"][0]["fileSize"] == len(b"png-bytes")
    assert body["files"][0]["contentType"] == "image/png"


def test_oss_put_never_carries_the_platform_token():
    """预签名 URL 自带鉴权;再带 Authorization 会同时泄露 token 又让 OSS 签名校验失败。"""
    records = []
    client = make_client(_uploader_handler(records))

    client.upload_files(_files(1), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE")

    oss_calls = [record for record in records if record["host"] == "oss.example"]
    assert len(oss_calls) == 1
    assert oss_calls[0]["auth"] is None


def test_confirms_echoes_each_file_with_its_object_key_and_file_id():
    records = []
    client = make_client(_uploader_handler(records))

    client.upload_files(_files(2), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE")

    confirmed = records[-1]["body"]["files"]
    assert len(confirmed) == 2
    assert [item["fileId"] for item in confirmed] == [100, 101]
    for item in confirmed:
        assert item["objectKey"].startswith("v2/mockup/template-asset/")
        assert item["sceneCode"] == "MOCKUP_TEMPLATE_ASSET"


def test_upload_result_falls_back_to_token_ids_when_confirm_omits_them():
    """confirms 不返回 fileId/objectKey 时用 upload-tokens 的值,不能变成 None。"""
    records = []

    def handler(request):
        is_oss = request.url.host == "oss.example"
        body = json.loads(request.content) if request.content and not is_oss else None
        records.append({"path": request.url.path, "host": request.url.host, "body": body})
        if request.url.path.endswith("/upload-tokens"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {"uploadUrl": "https://oss.example/0", "objectKey": "k0", "fileId": 7}
                    ],
                },
            )
        if is_oss:
            return httpx.Response(200)
        return httpx.Response(200, json={"code": 0, "data": [{"success": True}]})

    result = make_client(handler).upload_files(
        _files(1), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE"
    )

    assert result == [{"fileId": 7, "objectKey": "k0"}]


def test_upload_batches_by_one_hundred():
    records = []
    client = make_client(_uploader_handler(records))

    client.upload_files(
        _files(250), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE"
    )

    token_calls = [r for r in records if r["path"].endswith("/upload-tokens")]
    assert [len(call["body"]["files"]) for call in token_calls] == [100, 100, 50]


def test_upload_requires_login():
    """写操作没 token 就该在本地拦下,不该先发到服务端。"""
    client = make_client(lambda request: httpx.Response(500), tokens=False)

    from temu_pod.cn_client import AuthRequired

    with pytest.raises(AuthRequired):
        client.upload_files(
            _files(1), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE"
        )


def test_oss_failure_is_reported_with_the_file_name():
    def handler(request):
        if request.url.path.endswith("/upload-tokens"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": [
                        {"uploadUrl": "https://oss.example/0", "objectKey": "k0", "fileId": 1}
                    ],
                },
            )
        if request.url.host == "oss.example":
            return httpx.Response(403)
        raise AssertionError("不该走到 confirms")

    with pytest.raises(CnError, match="layer_0.png"):
        make_client(handler).upload_files(
            _files(1), scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE"
        )


def test_empty_file_list_is_a_noop():
    def handler(request):
        raise AssertionError("没有文件就不该发请求")

    assert make_client(handler).upload_files(
        [], scene_code="MOCKUP_TEMPLATE_ASSET", biz_type="MOCKUP_TEMPLATE"
    ) == []
