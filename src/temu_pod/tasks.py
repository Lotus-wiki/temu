"""任务阶段判定与轮询。"""

from __future__ import annotations

import time

from temu_pod.cn_client import CnClient, CnError, NetworkError
from temu_pod.models import PublishItem, TaskRecord

PHASE_MOCKUP = "MOCKUP"
PHASE_WAIT_PUBLISH = "WAIT_PUBLISH"
PHASE_PUBLISHING = "PUBLISHING"
PHASE_SUCCESS = "SUCCESS"
PHASE_FAILED = "FAILED"
PHASE_UNKNOWN = "UNKNOWN"

TERMINAL_PHASES = {PHASE_SUCCESS, PHASE_FAILED}


def derive_phase(task: TaskRecord) -> str:
    """SUCCESS > FAILED > WAIT_PUBLISH > PUBLISHING > MOCKUP。

    注意:REVIEW_FIRST 任务套图完成后,listingStatus 仍停在 PROCESSING(2026-10-23
    实测),平台用 content="待上架" 表示可以发布。若只认 WAIT_PUBLISH,这类任务
    永远等不到,run 会一直轮询到超时。
    """
    total = task.total_count
    if total <= 0:
        return PHASE_UNKNOWN

    mockup_done = task.mockup_success_count >= total
    publish_done = task.publish_success_count >= total
    failed_done = task.failed_count > 0 and task.publish_success_count + task.failed_count >= total

    if publish_done or task.listing_status == "SUCCESS":
        return PHASE_SUCCESS
    if failed_done:
        return PHASE_FAILED
    if (
        mockup_done
        # IMMEDIATE 任务:平台给 WAIT_PUBLISH
        # REVIEW_FIRST 任务:listingStatus 一直是 PROCESSING,只把 content 置为"待上架"
        and (task.listing_status == "WAIT_PUBLISH" or task.content == "待上架")
        and task.publish_success_count == 0
        and task.failed_count == 0
    ):
        return PHASE_WAIT_PUBLISH
    if task.publish_success_count > 0 or task.failed_count > 0 or mockup_done:
        return PHASE_PUBLISHING
    return PHASE_MOCKUP


# 连续这么多次网络错误就放弃等待。单次抖动继续轮询,但网一直断着就别干等 30 分钟。
MAX_CONSECUTIVE_NETWORK_ERRORS = 6


def _poll(
    client: CnClient,
    task_id: int,
    *,
    timeout_s: float,
    interval_s: float,
    stop_phases: set[str],
) -> TaskRecord:
    deadline = time.monotonic() + timeout_s
    last: TaskRecord | None = None
    network_errors = 0
    last_network_error: str | None = None
    while True:
        try:
            records = client.get_task_page(task_id=task_id)
        except NetworkError as exc:
            # 单次抖动不该让整次等待白费;连续断开太多次则立刻收手,让调用方去核对
            network_errors += 1
            last_network_error = str(exc)
            if network_errors >= MAX_CONSECUTIVE_NETWORK_ERRORS:
                raise NetworkError(
                    f"连续 {network_errors} 次查询任务 {task_id} 失败,已停止等待:{last_network_error}"
                ) from exc
            records = []
        else:
            network_errors = 0
            last_network_error = None
        if records:
            last = records[0]
            if derive_phase(last) in stop_phases:
                return last
        if time.monotonic() >= deadline:
            detail = f"最后状态 {derive_phase(last)}" if last else "任务尚未出现在列表里"
            raise CnError(0, f"等待任务 {task_id} 超时({timeout_s}s),{detail}")
        time.sleep(interval_s)


def wait_for_mockup(
    client: CnClient, task_id: int, timeout_s: float = 1800, interval_s: float = 5.0
) -> TaskRecord:
    """等套图结束;到 WAIT_PUBLISH/SUCCESS/FAILED 都返回,由调用方决定下一步。"""
    return _poll(
        client,
        task_id,
        timeout_s=timeout_s,
        interval_s=interval_s,
        stop_phases={PHASE_WAIT_PUBLISH, PHASE_SUCCESS, PHASE_FAILED},
    )


def wait_for_publish(
    client: CnClient, task_id: int, timeout_s: float = 1800, interval_s: float = 5.0
) -> tuple[TaskRecord, list[PublishItem]]:
    """等上架结束,成功或失败都把子任务明细一并取回。"""
    task = _poll(
        client,
        task_id,
        timeout_s=timeout_s,
        interval_s=interval_s,
        stop_phases=TERMINAL_PHASES,
    )
    return task, client.get_publish_items(task_id)
