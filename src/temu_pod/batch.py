"""串行批次:一张图一件货,单件失败不影响其它件。

为什么一次只传一张:`shelf/task/submit` 的多图案模式会把多张图塞进同一个
任务,失败时只能整批重来;而用户要的是"记录失败项,继续跑剩下的"。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from temu_pod.cn_client import CnClient, CnError
from temu_pod.pipeline import run_one
from temu_pod.reports import ReportStore


@dataclass
class BatchItem:
    job_id: int
    pattern: Path
    ok: bool
    phase: str = ""
    task_id: int = 0
    error: str | None = None


@dataclass
class BatchResult:
    batch_id: int
    items: list[BatchItem] = field(default_factory=list)

    @property
    def failed(self) -> int:
        return sum(1 for item in self.items if not item.ok)

    @property
    def succeeded(self) -> int:
        return len(self.items) - self.failed


def run_batch(
    client: CnClient,
    reports: ReportStore,
    *,
    goods_id: int,
    preset_id: int,
    pattern_paths: list[Path],
    base_title: str,
    store_ids: list[int] | None = None,
    title_prefix: str = "",
    title_suffix: str = "",
    blocked_words: list[str] | None = None,
    sku_ids: tuple[int, ...] | None = None,
    template_ids: tuple[int, ...] | None = None,
    on_item: Callable[[BatchItem], None] | None = None,
    batch_id: int | None = None,
) -> BatchResult:
    """串行跑完所有图案。单件失败只记录,不中断批次。

    batch_id:网页端会先建批次(好在提交后立刻把 id 返给前端轮询),这里复用。
    """
    if not pattern_paths:
        raise CnError(0, "至少要有一张印花图")

    if batch_id is None:
        batch_id = reports.create_batch(
            goods_id, preset_id, base_title, total=len(pattern_paths)
        )
    reports.update_batch(batch_id, status="RUNNING")

    items: list[BatchItem] = []
    for index, path in enumerate(pattern_paths):
        try:
            result = run_one(
                client,
                reports,
                goods_id=goods_id,
                preset_id=preset_id,
                pattern_paths=[path],
                base_title=base_title,
                store_ids=store_ids,
                title_prefix=title_prefix,
                title_suffix=title_suffix,
                blocked_words=blocked_words,
                sku_ids=sku_ids,
                template_ids=template_ids,
                batch_id=batch_id,
            )
            item = BatchItem(
                job_id=result.job_id,
                pattern=path,
                ok=True,
                phase=result.phase,
                task_id=result.task_id,
            )
        except CnError as exc:
            # run_one 已经把错误写进 job,这里只把原因带出来
            item = BatchItem(
                job_id=_latest_job_id_of_batch(reports, batch_id),
                pattern=path,
                ok=False,
                error=str(exc),
            )

        items.append(item)
        reports.update_batch(
            batch_id,
            finished=index + 1,
            failed=sum(1 for done in items if not done.ok),
        )
        if on_item is not None:
            on_item(item)

    # 批次本身跑完了(单件失败不算批次失败)
    reports.update_batch(batch_id, status="DONE")
    return BatchResult(batch_id=batch_id, items=items)


def _latest_job_id_of_batch(reports: ReportStore, batch_id: int) -> int:
    """失败这一件的 job:只在本批次里找,避免抓到上一批的记录。

    若失败发生在 create_job 之前(例如图片格式校验),本批次还没有 job,返回 0。
    """
    jobs = reports.list_jobs_of_batch(batch_id)
    return int(jobs[-1]["id"]) if jobs else 0
