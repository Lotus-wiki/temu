"""批次执行器:网页端只负责入队,真正的串行跑图在这里。

单工作线程,批次之间排队执行——既不会并发打平台接口,也不会让同一份 token
被两个线程同时刷新。
"""

from __future__ import annotations

import queue
import sys
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from temu_pod.batch import run_batch
from temu_pod.reports import ReportStore


@dataclass(frozen=True)
class RunRequest:
    batch_id: int
    goods_id: int
    preset_id: int
    base_title: str
    pattern_paths: tuple[Path, ...]
    store_ids: tuple[int, ...] | None = None
    title_prefix: str = ""
    title_suffix: str = ""
    blocked_words: tuple[str, ...] = ()
    sku_ids: tuple[int, ...] | None = None
    template_ids: tuple[int, ...] | None = None


class BatchRunner:
    def __init__(
        self, reports: ReportStore, client_factory: Callable[[], Any]
    ) -> None:
        self._reports = reports
        self._client_factory = client_factory
        self._queue: queue.Queue[RunRequest | None] = queue.Queue()
        self._closed = False
        self._thread = threading.Thread(target=self._work, name="batch-runner", daemon=True)
        self._thread.start()

    def submit(
        self,
        *,
        goods_id: int,
        preset_id: int,
        base_title: str,
        pattern_paths: list[Path],
        store_ids: tuple[int, ...] | None = None,
        title_prefix: str = "",
        title_suffix: str = "",
        blocked_words: tuple[str, ...] = (),
        sku_ids: tuple[int, ...] | None = None,
        template_ids: tuple[int, ...] | None = None,
    ) -> int:
        """建批次并入队,立刻返回 batchId;跑图在后台线程里串行进行。"""
        if self._closed:
            raise RuntimeError("批次执行器已经关闭")
        paths = tuple(pattern_paths)
        # 批次先落库,前端拿到 id 就能轮询进度
        batch_id = self._reports.create_batch(
            goods_id, preset_id, base_title, total=len(paths)
        )
        self._queue.put(
            RunRequest(
                batch_id=batch_id,
                goods_id=goods_id,
                preset_id=preset_id,
                base_title=base_title,
                pattern_paths=paths,
                store_ids=store_ids,
                title_prefix=title_prefix,
                title_suffix=title_suffix,
                blocked_words=blocked_words,
                sku_ids=sku_ids,
                template_ids=template_ids,
            )
        )
        return batch_id

    def shutdown(self, timeout: float | None = 30) -> None:
        if self._closed:
            return
        self._closed = True
        self._queue.put(None)
        self._thread.join(timeout=timeout)

    def _work(self) -> None:
        while True:
            request = self._queue.get()
            try:
                if request is None:
                    return
                self._execute(request)
            finally:
                self._queue.task_done()

    def _execute(self, request: RunRequest) -> None:
        try:
            client = self._client_factory()
        except SystemExit as exc:
            # 没登录时 _make_client 直接 SystemExit;它继承 BaseException,
            # 不接住会把整个工作线程带走,批次永远停在 RUNNING。
            print(f"批次 {request.batch_id} 无法启动:{exc}", file=sys.stderr)
            self._reports.update_batch(request.batch_id, status="FAILED")
            return
        try:
            run_batch(
                client,
                self._reports,
                goods_id=request.goods_id,
                preset_id=request.preset_id,
                pattern_paths=list(request.pattern_paths),
                base_title=request.base_title,
                store_ids=list(request.store_ids) if request.store_ids else None,
                title_prefix=request.title_prefix,
                title_suffix=request.title_suffix,
                blocked_words=list(request.blocked_words),
                sku_ids=request.sku_ids,
                template_ids=request.template_ids,
                batch_id=request.batch_id,
            )
        except Exception as exc:  # 兜底:批次不能永远停在 RUNNING
            # run_one 已经把单件的 CnError 写进 job;能走到这里的是更外层的意外
            print(f"批次 {request.batch_id} 意外中断:{exc}", file=sys.stderr)
            self._reports.update_batch(request.batch_id, status="FAILED")
        finally:
            client.close()
