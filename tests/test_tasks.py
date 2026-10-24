"""任务端点、阶段判定、轮询与发布门测试。"""

from __future__ import annotations

import json

import httpx
import pytest
from helpers import _fixture, make_client

from temu_pod.cn_client import CnError
from temu_pod.models import TaskRecord
from temu_pod.tasks import (
    PHASE_FAILED,
    PHASE_MOCKUP,
    PHASE_PUBLISHING,
    PHASE_SUCCESS,
    PHASE_UNKNOWN,
    PHASE_WAIT_PUBLISH,
    derive_phase,
    wait_for_mockup,
    wait_for_publish,
)


def _task_record(
    *, total=2, mockup=0, publish_ok=0, failed=0, listing="PROCESSING", task_id=20562, content=""
):
    return TaskRecord(
        task_id=task_id,
        goods_id=96,
        store_id=1216,
        total_count=total,
        mockup_success_count=mockup,
        publish_success_count=publish_ok,
        success_count=publish_ok,
        failed_count=failed,
        listing_status=listing,
        tab_code="ALL",
        content=content,
    )


def _task_record_json(
    *, total=2, mockup=0, publish_ok=0, failed=0, listing="PROCESSING", task_id=20562, content=""
):
    """轮询响应里是 JSON,所以这里给 dict 而不是数据类。"""
    return {
        "taskId": task_id,
        "goodsId": 96,
        "storeId": 1216,
        "totalCount": total,
        "mockupSuccessCount": mockup,
        "publishSuccessCount": publish_ok,
        "successCount": publish_ok,
        "failedCount": failed,
        "listingStatus": listing,
        "tabCode": "ALL",
        "content": content,
    }


@pytest.mark.parametrize(
    "total,mockup,pub_ok,failed,listing,expected",
    [
        (10, 3, 0, 0, "PROCESSING", PHASE_MOCKUP),
        (10, 10, 0, 0, "WAIT_PUBLISH", PHASE_WAIT_PUBLISH),
        # 套图好了但既没标待上架、也没开始上架:仍按进行中处理,继续等
        (10, 10, 0, 0, "PROCESSING", PHASE_PUBLISHING),
        (10, 10, 4, 0, "PROCESSING", PHASE_PUBLISHING),
        (10, 10, 10, 0, "SUCCESS", PHASE_SUCCESS),
        (10, 10, 8, 2, "PROCESSING", PHASE_FAILED),
        (10, 10, 0, 10, "PROCESSING", PHASE_FAILED),
        (10, 10, 5, 3, "PROCESSING", PHASE_PUBLISHING),  # 失败+成功还没凑满
        (0, 0, 0, 0, "PROCESSING", PHASE_UNKNOWN),
    ],
)
def test_derive_phase(total, mockup, pub_ok, failed, listing, expected):
    task = _task_record(total=total, mockup=mockup, publish_ok=pub_ok, failed=failed, listing=listing)
    assert derive_phase(task) == expected


def test_success_wins_over_failed_count():
    task = _task_record(total=2, mockup=2, publish_ok=2, failed=0, listing="SUCCESS")
    assert derive_phase(task) == PHASE_SUCCESS


def test_submit_task_posts_payload_and_parses_result():
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json=_fixture("submit.response.json"))

    batch_no, task_ids = make_client(handler).submit_task({"goodsId": 96})
    assert seen["path"].endswith("/merchant/selection/shelf/task/submit")
    assert seen["body"] == {"goodsId": 96}
    assert (batch_no, task_ids) == ("SSB202610231123183996203", [20562])


def test_publish_start_refuses_without_confirmation():
    called = []

    def handler(request):
        called.append(request.url)
        return httpx.Response(200, json={"code": 0, "data": None})

    with pytest.raises(CnError) as exc:
        make_client(handler).publish_start(task_id=20562)
    assert "确认" in str(exc.value)
    assert called == []  # 一个请求都没打出去


def test_publish_start_sends_task_id_when_confirmed():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": None})

    make_client(handler).publish_start(task_id=20562, confirm_publish=True)
    assert seen["body"] == {"taskId": 20562}


def test_publish_start_sends_sub_task_ids_when_confirmed():
    seen = {}

    def handler(request):
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": None})

    make_client(handler).publish_start(sub_task_ids=[1, 2], confirm_publish=True)
    assert seen["body"] == {"subTaskIds": [1, 2]}


def test_get_task_page_passes_task_id_filter():
    seen = {}

    def handler(request):
        seen["url"] = str(request.url)
        return httpx.Response(200, json=_fixture("task_page.response.json"))

    tasks = make_client(handler).get_task_page(task_id=20562)
    assert "taskId=20562" in seen["url"]
    assert tasks[0].task_id == 20562


def test_wait_for_mockup_polls_until_wait_publish():
    states = iter(
        [
            [_task_record_json(total=2, mockup=1)],
            # 真实 REVIEW_FIRST:套图完成后 listingStatus 仍是 PROCESSING,content 才是"待上架"
            [_task_record_json(total=2, mockup=2, listing="PROCESSING", content="待上架")],
        ]
    )

    def handler(request):
        return httpx.Response(
            200, json={"code": 0, "data": {"tabs": [], "page": {"records": next(states)}}}
        )

    task = wait_for_mockup(make_client(handler), 20562, timeout_s=5, interval_s=0.01)
    assert derive_phase(task) == PHASE_WAIT_PUBLISH


def test_wait_for_mockup_raises_on_timeout():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"tabs": [], "page": {"records": []}}})

    with pytest.raises(CnError) as exc:
        wait_for_mockup(make_client(handler), 20562, timeout_s=0.05, interval_s=0.01)
    assert "超时" in str(exc.value)


def test_wait_for_publish_returns_items_on_success():
    def handler(request):
        if "publish-items" in request.url.path:
            return httpx.Response(200, json=_fixture("publish_items.response.json"))
        return httpx.Response(
            200,
            json={
                "code": 0,
                "data": {
                    "tabs": [],
                    "page": {
                        "records": [
                            _task_record_json(
                                total=2, mockup=2, publish_ok=2, failed=0, listing="SUCCESS"
                            )
                        ]
                    },
                },
            },
        )

    task, items = wait_for_publish(make_client(handler), 20562, timeout_s=5, interval_s=0.01)
    assert derive_phase(task) == PHASE_SUCCESS
    assert len(items) == 2


def test_poll_survives_a_transient_network_error():
    """轮询期间一次连接重置不该让整次发布白等:继续轮询,直到拿到终态。"""
    responses = iter(
        [
            httpx.ConnectError("reset", request=httpx.Request("GET", "http://x")),
            [_task_record_json(total=2, mockup=2, publish_ok=2, listing="SUCCESS")],
        ]
    )

    def handler(request):
        if "publish-items" in request.url.path:
            return httpx.Response(200, json=_fixture("publish_items.response.json"))
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return httpx.Response(200, json={"code": 0, "data": {"tabs": [], "page": {"records": item}}})

    task = wait_for_publish(make_client(handler), 20562, timeout_s=5, interval_s=0.01)[0]
    assert derive_phase(task) == PHASE_SUCCESS


def test_poll_gives_up_after_consecutive_network_errors():
    """网一直断就别干等 30 分钟:连续失败到上限立刻收手,由调用方去核对。"""
    calls = {"n": 0}

    def handler(request):
        calls["n"] += 1
        raise httpx.ConnectError("reset", request=request)

    with pytest.raises(CnError) as exc:
        wait_for_mockup(make_client(handler), 20562, timeout_s=1800, interval_s=0.01)
    assert "网络" in str(exc.value)
    assert "停止等待" in str(exc.value)
    assert calls["n"] == 6  # 不是死等 1800 秒


def test_poll_resets_error_counter_after_a_successful_poll():
    """中间成功过一次就说明网是通的,计数要清零,别被零星抖动拖垮。"""
    responses = iter(
        [
            httpx.ConnectError("reset", request=httpx.Request("GET", "http://x")),
            [_task_record_json(total=2, mockup=1)],
            httpx.ConnectError("reset", request=httpx.Request("GET", "http://x")),
            [_task_record_json(total=2, mockup=1)],
            httpx.ConnectError("reset", request=httpx.Request("GET", "http://x")),
            [_task_record_json(total=2, mockup=2, publish_ok=2, listing="SUCCESS")],
        ]
    )

    def handler(request):
        if "publish-items" in request.url.path:
            return httpx.Response(200, json=_fixture("publish_items.response.json"))
        item = next(responses)
        if isinstance(item, Exception):
            raise item
        return httpx.Response(200, json={"code": 0, "data": {"tabs": [], "page": {"records": item}}})

    task = wait_for_publish(make_client(handler), 20562, timeout_s=10, interval_s=0.01)[0]
    assert derive_phase(task) == PHASE_SUCCESS
