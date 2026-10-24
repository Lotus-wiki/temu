"""单件编排:整个流程里唯一知道"下一步做什么"的地方。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from temu_pod.cn_client import CnClient, CnError, NetworkError
from temu_pod.gallery import upload_patterns
from temu_pod.payload import (
    build_submit_payload,
    check_sku_subset,
    check_template_selection,
    validate_payload,
)
from temu_pod.reports import ReportStore
from temu_pod.tasks import (
    PHASE_FAILED,
    PHASE_SUCCESS,
    PHASE_WAIT_PUBLISH,
    derive_phase,
    wait_for_mockup,
    wait_for_publish,
)
from temu_pod.titles import check_rows, normalize_row

# 前端 _o=1e3:单次最多 1000 张印花图
MAX_PATTERN_IMAGES = 1000


@dataclass
class RunResult:
    job_id: int
    phase: str
    task_id: int
    publish_ready: bool
    error: str | None = None


class PublishUncertain(CnError):
    """发布请求已经发出,但没拿到最终结果。

    这不是"发布失败":平台很可能已经在处理甚至已经上架。**绝不能自动重发**,
    正确做法是稍后 `sync` 一次,按平台真实状态补本地记录。
    """

    def __init__(self, task_id: int, reason: str) -> None:
        super().__init__(
            0,
            f"task {task_id} 的发布结果未知({reason})。请求已经发出,平台可能已上架;"
            f"不要重复发布,稍后用 `temu-pod sync --job-id <id>` 或网页「核对」按钮确认",
        )
        self.task_id = task_id


def run_one(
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
    batch_id: int | None = None,
) -> RunResult:
    """跑到"待发布"为止。绝不调用 publish_start —— 那是人的决定。"""
    if not pattern_paths:
        raise CnError(0, "至少要有一张印花图")
    if len(pattern_paths) > MAX_PATTERN_IMAGES:
        raise CnError(0, f"单次最多 {MAX_PATTERN_IMAGES} 张印花图,当前 {len(pattern_paths)} 张")

    job_id = reports.create_job(goods_id, preset_id, str(pattern_paths[0]), batch_id=batch_id)
    try:
        reports.add_event(job_id, "upload", f"{len(pattern_paths)} 张")
        images = upload_patterns(client, list(pattern_paths))
        reports.record(
            job_id,
            gallery_image_id=images[0].gallery_image_id,
            picture_no=images[0].picture_no,
        )

        reports.add_event(job_id, "title", f"{len(images)} 张")
        # 前缀/后缀/违禁词一律作为参数交给平台,本地不拼进标题字符串
        rows = client.generate_titles(
            goods_id,
            images,
            base_title,
            prefix=title_prefix,
            suffix=title_suffix,
            blocked_words=blocked_words,
        )
        expected = [image.picture_no for image in images]
        problems = check_rows(rows, expected)
        if problems:
            raise CnError(0, "标题校验未通过:" + "；".join(problems))
        reports.record(job_id, title_cn=normalize_row(rows[0])["titleCn"])

        init = client.get_shelf_init(goods_id)
        preset = client.get_preset_detail(preset_id, goods_id)
        goods = client.get_goods_detail(goods_id)

        subset_problems = check_sku_subset(preset, sku_ids)
        if subset_problems:
            raise CnError(0, "SKU 选择有误:" + "；".join(subset_problems))

        # 指定了模板就必须能核对到;没系统模板时也要拉一次——报"没有选模板"时
        # 得把账号下有哪些自建模板一起说清楚,不然用户只能干瞪眼
        need_custom = bool(template_ids) or not init.mockup_templates
        custom_templates = client.list_custom_templates() if need_custom else []
        template_problems = check_template_selection(init, custom_templates, template_ids)
        if template_problems:
            raise CnError(0, "模板选择有误:" + "；".join(template_problems))

        payload = build_submit_payload(
            init=init,
            preset=preset,
            goods=goods,
            pattern_images=images,
            titles=rows,
            public_base_url=init.pattern_image_public_base_url,
            store_ids=store_ids,
            sku_ids=sku_ids,
            template_ids=template_ids,
            custom_templates=custom_templates,
        )
        payload_problems = validate_payload(payload)
        if payload_problems:
            raise CnError(0, "提交载荷校验未通过:" + "；".join(payload_problems))

        reports.add_event(job_id, "submit", f"goods={goods_id} preset={preset_id}")
        batch_no, task_ids = client.submit_task(payload)
        task_id = task_ids[0] if task_ids else 0
        reports.record(job_id, submit_batch_no=batch_no, task_id=task_id)

        reports.add_event(job_id, "mockup", f"task={task_id}")
        task = wait_for_mockup(client, task_id)
        phase = derive_phase(task)
        reports.record(job_id, phase=phase)
    except CnError as exc:
        reports.record(job_id, error=str(exc))
        raise

    return RunResult(
        job_id=job_id,
        phase=phase,
        task_id=task_id,
        publish_ready=phase in (PHASE_WAIT_PUBLISH, PHASE_SUCCESS),
    )


def publish_and_wait(
    client: CnClient,
    reports: ReportStore,
    *,
    job_id: int,
    task_id: int,
    timeout_s: float = 1800,
    interval_s: float = 5.0,
) -> tuple:
    """真实发布。调用方必须已经拿到用户确认——这个函数不做二次把关。

    分三种结局:
    - 拿到终态:落库,正常返回;
    - 平台明确拒绝(业务错误):抛出,本地没变;
    - 请求已发出但结果未知(断网/轮询超时):抛 PublishUncertain,**绝不重发**。
    """
    reports.add_event(job_id, "publish", f"task={task_id}")
    try:
        client.publish_start(task_id=task_id, confirm_publish=True)
    except NetworkError as exc:
        # 连发布请求本身都可能已经到服务端了,不能当"没发"
        reports.add_event(job_id, "publish-unknown", str(exc))
        raise PublishUncertain(task_id, str(exc)) from exc

    try:
        task, items = wait_for_publish(
            client, task_id, timeout_s=timeout_s, interval_s=interval_s
        )
    except CnError as exc:
        reports.add_event(job_id, "publish-unknown", str(exc))
        raise PublishUncertain(task_id, str(exc)) from exc

    spu_list = [item.spu for item in items if item.spu]
    reports.record(job_id, phase=derive_phase(task), spu_list=spu_list)
    reports.add_event(job_id, "publish-done", f"spu={len(spu_list)} 个")
    return task, items


def sync_job(client: CnClient, reports: ReportStore, *, job_id: int) -> dict:
    """按平台真实状态校正本地 job(只读平台 + 写本地,不会发任何发布请求)。

    典型用途:发布请求发出后本地没等到结果,回来核对到底上架没有。
    """
    job = reports.get_job(job_id)
    if job is None:
        raise CnError(0, f"找不到 job {job_id}")
    task_id = job.get("task_id")
    if not task_id:
        raise CnError(0, f"job {job_id} 还没有 taskId,没有可核对的状态")

    records = client.get_task_page(task_id=int(task_id))
    if not records:
        raise CnError(0, f"平台上找不到任务 {task_id},无法核对")

    phase = derive_phase(records[0])
    fields: dict = {"phase": phase}
    if phase == PHASE_SUCCESS:
        spu_list = [item.spu for item in client.get_publish_items(int(task_id)) if item.spu]
        fields["spu_list"] = spu_list
    reports.record(job_id, **fields)
    reports.add_event(job_id, "sync", f"task={task_id} 平台状态={phase}")
    return reports.get_job(job_id) or job