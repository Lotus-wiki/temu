import httpx
import pytest

from temu_pod.cn_client import CnClient, CnError


def make_client(handler):
    return CnClient(http=httpx.Client(transport=httpx.MockTransport(handler)), tokens=None)


def test_returns_data_on_success():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "message": "success", "data": {"x": 1}})

    assert make_client(handler).request("GET", "/ping") == {"x": 1}


def test_nonzero_code_raises():
    def handler(request):
        return httpx.Response(
            200,
            json={"code": 40001, "message": "参数错误", "traceId": "t1", "data": None},
        )

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/ping")
    assert exc.value.code == 40001
    assert exc.value.trace_id == "t1"
    assert "参数错误" in str(exc.value)


def test_http_error_raises():
    def handler(request):
        return httpx.Response(500, text="oops")

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/ping")
    assert exc.value.code == 500


def test_non_json_body_raises_clear_error():
    def handler(request):
        return httpx.Response(200, text="<html>gateway</html>")

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/ping")
    assert "非 JSON" in str(exc.value)


def test_sends_bearer_when_tokens_present():
    seen = {}

    def handler(request):
        seen["auth"] = request.headers.get("Authorization")
        return httpx.Response(200, json={"code": 0, "data": {}})

    from temu_pod.models import Tokens

    CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("tok", "ref"),
    ).request("GET", "/ping")
    assert seen["auth"] == "Bearer tok"
