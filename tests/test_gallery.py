"""图库上传测试:三段式、OSS 无 token、配额与格式校验。"""

from __future__ import annotations

import json

import httpx
import pytest
from helpers import _tiny_png, make_client

from temu_pod.cn_client import CnClient, CnError
from temu_pod.gallery import upload_patterns
from temu_pod.models import Tokens


def test_create_uploads_uses_selection_pattern_usage():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "allowed": True,
                    "availableBytes": 1000,
                    "items": [
                        {
                            "galleryImageId": 1,
                            "clientItemNo": "1-x",
                            "objectKey": "k",
                            "uploadUrl": "https://oss.example/k",
                            "headers": {"Content-Type": "image/png"},
                        }
                    ],
                },
            },
        )

    allowed, available, tokens = make_client(handler).create_gallery_uploads(
        [
            {
                "clientItemNo": "1-x",
                "originalFileName": "图案 1.png",
                "fileSize": 10,
                "contentType": "image/png",
            }
        ],
        request_no="req-1",
    )
    body = seen["body"]
    assert body["usage"] == "SELECTION_PATTERN"
    assert body["targetFolderId"] == 0
    assert body["requestNo"] == "req-1"
    assert body["items"][0]["originalFileName"] == "图案 1.png"
    assert (allowed, available) == (True, 1000)
    assert tokens[0].upload_url == "https://oss.example/k"


def test_create_uploads_reports_quota_refusal():
    def handler(request):
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "allowed": False,
                    "requestedBytes": 500,
                    "availableBytes": 100,
                    "items": [],
                },
            },
        )

    allowed, available, tokens = make_client(handler).create_gallery_uploads(
        [{"clientItemNo": "1-x", "originalFileName": "a.png", "fileSize": 500, "contentType": "image/png"}],
        request_no="r",
    )
    assert (allowed, available, tokens) == (False, 100, [])


def test_put_to_oss_sends_no_authorization_header():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        seen["ctype"] = request.headers.get("Content-Type")
        seen["body"] = request.content
        return httpx.Response(200)

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("secret-token", "r1"),
    )
    client.put_to_oss("https://oss.example/k?sig=1", b"PNGDATA", {"Content-Type": "image/png"})
    assert seen["auth"] is None  # OSS 绝不能拿到我们的 token
    assert seen["ctype"] == "image/png"
    assert seen["body"] == b"PNGDATA"


def test_put_to_oss_raises_cn_error_on_non_2xx():
    client = make_client(lambda request: httpx.Response(403, text="denied"))
    with pytest.raises(CnError) as exc:
        client.put_to_oss("https://oss.example/k", b"x", {})
    assert exc.value.code == 403


def test_confirm_returns_picture_no_and_failure_count():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "successCount": 1,
                    "failedCount": 1,
                    "items": [
                        {
                            "galleryImageId": 9,
                            "success": True,
                            "pictureNo": "TJ26X",
                            "originalFileName": "a.png",
                        },
                        {"galleryImageId": 10, "success": False, "errorMessage": "确认失败"},
                    ],
                },
            },
        )

    images, failed = make_client(handler).confirm_gallery_uploads([9, 10])
    assert seen["body"] == {"galleryImageIds": [9, 10]}
    assert images[0].picture_no == "TJ26X"
    assert failed == 1


def test_upload_patterns_runs_three_steps_and_maps_names(tmp_path):
    calls = []

    def handler(request):
        calls.append(request.method)
        if request.url.path.endswith("/merchant/gallery/storage"):
            return httpx.Response(200, json={"code": 0, "data": {"availableBytes": 10**9}})
        if request.url.path.endswith("/merchant/gallery/uploads"):
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "allowed": True,
                        "availableBytes": 10**9,
                        "items": [
                            {
                                "galleryImageId": 9,
                                "clientItemNo": body["items"][0]["clientItemNo"],
                                "objectKey": "k9",
                                "uploadUrl": "https://oss.example/k9",
                                "headers": {},
                            }
                        ],
                    },
                },
            )
        if request.url.host == "oss.example":
            return httpx.Response(200)
        if request.url.path.endswith("/gallery/uploads/confirm"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "successCount": 1,
                        "failedCount": 0,
                        "items": [
                            {
                                "galleryImageId": 9,
                                "success": True,
                                "pictureNo": "TJ26TEST",
                                "originalFileName": "a.png",
                            }
                        ],
                    },
                },
            )
        raise AssertionError(request.url)

    images = upload_patterns(make_client(handler), [_tiny_png(tmp_path / "a.png")])
    assert images[0].picture_no == "TJ26TEST"
    assert images[0].file_name == "a.png"
    assert calls[0] == "GET" and calls.count("PUT") == 1


def test_upload_patterns_rejects_oversize_and_bad_suffix(tmp_path):
    big = tmp_path / "big.png"
    big.write_bytes(b"x" * (10 * 1024 * 1024 + 1))
    with pytest.raises(CnError) as exc:
        upload_patterns(make_client(lambda r: httpx.Response(200)), [big])
    assert "10MB" in str(exc.value)

    gif = tmp_path / "a.gif"
    gif.write_bytes(b"GIF89a")
    with pytest.raises(CnError):
        upload_patterns(make_client(lambda r: httpx.Response(200)), [gif])


def test_upload_patterns_stops_when_quota_insufficient(tmp_path):
    def handler(request):
        if request.url.path.endswith("/merchant/gallery/storage"):
            return httpx.Response(200, json={"code": 0, "data": {"availableBytes": 1}})
        raise AssertionError("配额不足时不应发起上传")

    with pytest.raises(CnError) as exc:
        upload_patterns(make_client(handler), [_tiny_png(tmp_path / "a.png")])
    assert "空间" in str(exc.value)
