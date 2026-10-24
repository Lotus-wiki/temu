import httpx
import pytest

from temu_pod.cn_client import CnClient, CnError, NetworkError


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


# ---- Task 5: token 续期 ----

from datetime import datetime, timedelta, timezone

from temu_pod.cn_client import AuthRequired
from temu_pod.models import Tokens


def _ok(data=None):
    # 不能写 data or {}:那会把 0 / [] / False 这些合法载荷悄悄换成 {}
    return httpx.Response(200, json={"code": 0, "message": "success", "data": {} if data is None else data})


def test_401_triggers_refresh_and_retry():
    calls = []

    def handler(request):
        calls.append((request.url.path, request.headers.get("Authorization")))
        if request.url.path.endswith("/auth/refresh"):
            return _ok({"accessToken": "new", "refreshToken": "r2"})
        if request.headers.get("Authorization") == "Bearer new":
            return _ok({"ok": True})
        return httpx.Response(401, json={"code": 401, "message": "unauthorized"})

    saved = []
    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
        on_tokens=saved.append,
    )
    assert client.request("GET", "/x") == {"ok": True}
    assert [c[0] for c in calls] == ["/api/x", "/api/auth/refresh", "/api/x"]
    assert saved[-1].access_token == "new"


def test_refresh_failure_raises_auth_required():
    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            return httpx.Response(401, json={"code": 401})
        return httpx.Response(401, json={"code": 401})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
    )
    with pytest.raises(AuthRequired):
        client.request("GET", "/x")


def test_no_refresh_loop_when_refresh_itself_401s():
    count = {"n": 0}

    def handler(request):
        count["n"] += 1
        return httpx.Response(401, json={"code": 401})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
    )
    with pytest.raises(AuthRequired):
        client.request("GET", "/x")
    assert count["n"] <= 2


def test_expired_token_refreshes_before_request():
    seen = []

    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            return _ok({"accessToken": "fresh", "refreshToken": "r2"})
        seen.append(request.headers.get("Authorization"))
        return _ok({})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("stale", "r1", datetime.now(timezone.utc) - timedelta(minutes=1), None),
    )
    client.request("GET", "/x")
    assert seen == ["Bearer fresh"]


def test_write_request_without_tokens_raises_auth_required():
    def handler(request):
        return _ok({})

    client = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(AuthRequired):
        client.request("POST", "/x", json={})


# ---- Task 8: 只读业务方法 ----

import json
from pathlib import Path

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_get_shelf_init_hits_expected_url():
    requested = {}

    def handler(request):
        requested["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("shelf_init.response.json"))

    parsed = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler))).get_shelf_init(96)
    assert parsed.goods.goods_id == 96
    assert requested["url"] == "https://taojinchuhai.cn/api/merchant/selection/shelf/init?goodsId=96"


def test_list_presets_passes_paging():
    requested = {}

    def handler(request):
        requested["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("preset_page.response.json"))

    CnClient(http=httpx.Client(transport=httpx.MockTransport(handler))).list_presets(96, page_no=2, page_size=5)
    assert "pageNo=2" in requested["url"]
    assert "pageSize=5" in requested["url"]


def test_get_preset_detail_passes_both_ids():
    requested = {}

    def handler(request):
        requested["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("preset_detail.response.json"))

    detail = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler))).get_preset_detail(1208, 96)
    assert detail.preset_id == 1208
    assert "presetId=1208" in requested["url"]
    assert "goodsId=96" in requested["url"]


# ---- Final review fixes (client) ----


def test_http_400_with_envelope_keeps_server_message_and_trace():
    def handler(request):
        return httpx.Response(
            400,
            json={"code": 40001, "message": "商品不存在或无权访问", "traceId": "trace-abc"},
        )

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/x")
    assert exc.value.code == 40001
    assert "商品不存在或无权访问" in exc.value.message
    assert exc.value.trace_id == "trace-abc"


def test_non_object_json_body_raises_cn_error():
    def handler(request):
        return httpx.Response(200, json=[1, 2, 3])

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/x")
    assert "非对象" in str(exc.value)


def test_string_code_is_parsed_as_int():
    def handler(request):
        return httpx.Response(200, json={"code": "40001", "message": "boom"})

    with pytest.raises(CnError) as exc:
        make_client(handler).request("GET", "/x")
    assert exc.value.code == 40001


def test_string_zero_code_is_success():
    def handler(request):
        return httpx.Response(200, json={"code": "0", "data": {"ok": 1}})

    assert make_client(handler).request("GET", "/x") == {"ok": 1}


def test_401_after_successful_refresh_raises_auth_required():
    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            return _ok({"accessToken": "new2", "refreshToken": "r3"})
        return httpx.Response(401, json={"code": 401})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
    )
    with pytest.raises(AuthRequired):
        client.request("GET", "/x")


def test_unauthenticated_get_401_raises_auth_required():
    def handler(request):
        return httpx.Response(401, json={"code": 401})

    client = CnClient(http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(AuthRequired):
        client.request("GET", "/x")


def test_refresh_response_without_expiry_does_not_cause_storm():
    refresh_calls = {"n": 0}

    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            refresh_calls["n"] += 1
            return _ok({"accessToken": "fresh", "refreshToken": "r2"})  # 不带到期时间
        return _ok({})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("stale", "r1", datetime.now(timezone.utc) - timedelta(minutes=1), None),
    )
    for _ in range(4):
        client.request("GET", "/x")
    assert refresh_calls["n"] == 1


def test_refresh_returning_code_500_raises_auth_required():
    def handler(request):
        if request.url.path.endswith("/auth/refresh"):
            return httpx.Response(200, json={"code": 500, "message": "boom"})
        return httpx.Response(401, json={"code": 401})

    client = CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("old", "r1"),
    )
    with pytest.raises(AuthRequired) as exc:
        client.request("GET", "/x")
    assert "boom" in str(exc.value)


def test_transport_error_becomes_network_error():
    """连接被重置/超时不能让 traceback 冒到用户脸上:统一包成可读的异常。"""

    def handler(request):
        raise httpx.ConnectError("connection reset", request=request)

    with pytest.raises(NetworkError) as exc:
        make_client(handler).request("GET", "/x")
    assert "网络" in str(exc.value)


def test_network_error_is_a_cn_error():
    """上层到处都在 except CnError,网络异常必须能被同一处接住。"""
    assert issubclass(NetworkError, CnError)
