"""命令行入口:login 导入 token,goods 查询只读数据。"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from temu_pod.batch import run_batch
from temu_pod.cn_client import CnClient, CnError
from temu_pod.config import (
    DEFAULT_TITLE_PREFIX,
    TEMPLATE_SLICE_SIZE,
    data_dir,
    db_path,
)
from temu_pod.imaging import ImageQualityError
from temu_pod.models import PresetDetail, ShelfInit, Tokens, tokens_from_browser_json
from temu_pod.pipeline import PublishUncertain, publish_and_wait, run_one, sync_job
from temu_pod.reports import ReportStore
from temu_pod.settings import SettingsStore
from temu_pod.store import Store
from temu_pod.tasks import PHASE_SUCCESS, derive_phase
from temu_pod.template_fetch import (
    default_download_dir,
    download_template,
    list_system_templates,
    slugify,
    upload_downloaded_template,
)
from temu_pod.template_pipeline import build_local_template, upload_template
from temu_pod.web.runner import BatchRunner
from temu_pod.web.server import ServerContext, create_server

_DEFAULT_ACCOUNT = "default"

# 发布后的轮询间隔。抽成模块常量是为了测试能调小,免得每条用例真等 5 秒。
PUBLISH_POLL_INTERVAL_S = 5.0


def _make_client() -> CnClient:
    store = Store(db_path())
    tokens = store.load_tokens(_DEFAULT_ACCOUNT)
    if tokens is None:
        raise SystemExit("未找到 token,请先运行:temu-pod login --token-json <文件>")

    def save(new_tokens: Tokens) -> None:
        store.save_tokens(_DEFAULT_ACCOUNT, new_tokens)

    return CnClient(tokens=tokens, on_tokens=save)


def _cmd_login(args: argparse.Namespace) -> int:
    source = Path(args.token_json)
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"读取 token 文件失败: {exc}", file=sys.stderr)
        return 1
    try:
        tokens = tokens_from_browser_json(raw)
    except ValueError as exc:
        print(f"token 内容不合法: {exc}", file=sys.stderr)
        return 1
    Store(db_path()).save_tokens(_DEFAULT_ACCOUNT, tokens)
    print(f"已保存 token(account={_DEFAULT_ACCOUNT})")
    return 0


def _print_preset_detail(detail: PresetDetail) -> None:
    print(f"预设: {detail.preset_name} (presetId={detail.preset_id})")
    print(f"  保存范围: {'、'.join(detail.save_scopes) or '-'}")
    print(f"  店铺: {'、'.join(str(s) for s in detail.store_ids) or '-'}")
    if detail.category is not None:
        print(f"  类目: {detail.category.name} [{detail.category.category_id}]")
    else:
        print("  类目: -")
    print(f"  SKU 数量: {detail.sku_count}")


def _print_shelf_init(init: ShelfInit) -> None:
    print(f"商品: {init.goods.title} (goodsId={init.goods.goods_id})")
    if init.category is not None:
        print(f"类目: {init.category.name} [{init.category.category_id}] {init.category.path}")
    else:
        print("类目: -")

    if init.stores:
        print("店铺:")
        for store in init.stores:
            print(f"  - {store.store_name} (storeId={store.store_id})")
    else:
        print("店铺: -")

    if init.mockup_templates:
        print("系统模板:")
        for template in init.mockup_templates:
            carousel = sum(1 for i in template.images if i.image_type == "CAROUSEL")
            sku_preview = sum(1 for i in template.images if i.image_type == "SKU_PREVIEW")
            print(
                f"  - {template.template_name} (templateId={template.template_id}, "
                f"{template.owner_type}) CAROUSEL={carousel} SKU_PREVIEW={sku_preview}"
            )
    else:
        # 系统模板为空时,自建模板只能靠 mockup-templates/options 拿(见 cmd templates)
        print("系统模板: - (该商品没有系统模板,用 templates 命令查自建模板)")

    columns = "、".join(init.sku.spec_columns) if init.sku.spec_columns else "-"
    print(f"SKU 规格列: {columns}")
    for spec in init.sku.specs:
        values = "、".join(v.spec_value for v in spec.values) or "-"
        print(f"  - {spec.spec_name}: {values}")
    print(f"SKU 数量: {len(init.sku.skus)}")


def _cmd_goods(args: argparse.Namespace) -> int:
    client = _make_client()
    try:
        init = client.get_shelf_init(args.goods_id)
        _print_shelf_init(init)
        if args.preset_id is not None:
            _print_preset_detail(client.get_preset_detail(args.preset_id, args.goods_id))
    except CnError as exc:
        print(f"查询失败: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()
    return 0


def _cmd_templates(args: argparse.Namespace) -> int:
    """列出商品可用的套图模板:系统 + 自建。

    平台把两者分开放,shelf/init 只给系统模板;地垫这类商品的系统模板为空,
    只查一处会以为"账号下没有模板"。
    """
    client = _make_client()
    try:
        init = client.get_shelf_init(args.goods_id)
        custom = client.list_custom_templates()
    except CnError as exc:
        print(f"查询失败: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    print(f"商品: {init.goods.title} (goodsId={init.goods.goods_id})")
    print("系统模板:")
    if init.mockup_templates:
        for template in init.mockup_templates:
            carousel = sum(1 for i in template.images if i.image_type == "CAROUSEL")
            sku_preview = sum(1 for i in template.images if i.image_type == "SKU_PREVIEW")
            print(
                f"  - {template.template_name} (templateId={template.template_id}) "
                f"CAROUSEL={carousel} SKU_PREVIEW={sku_preview}"
            )
    else:
        print("  -")
    print("自建模板:")
    if custom:
        for template in custom:
            print(
                f"  - {template.template_name} (templateId={template.template_id}) "
                f"CAROUSEL={len(template.carousel.slices)} "
                f"SKU_PREVIEW={len(template.sku_preview.slices) if template.sku_preview else 0}"
            )
    else:
        print("  -")
    if not init.mockup_templates and not custom:
        print("两边都为空:先到平台侧建套图模板,本地才发得出去。")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    patterns = [Path(p) for p in args.pattern]
    reports = ReportStore(db_path())
    client = _make_client()
    try:
        result = run_one(
            client,
            reports,
            goods_id=args.goods_id,
            preset_id=args.preset_id,
            pattern_paths=patterns,
            base_title=args.base_title,
            store_ids=args.store_id or None,
            # 未显式传 --title-prefix 时用默认的【JIT】;传空串表示确实不要前缀
            title_prefix=(
                DEFAULT_TITLE_PREFIX if args.title_prefix is None else args.title_prefix
            ),
            blocked_words=list(args.blocked_word or []),
            template_ids=tuple(args.template_id or ()),
        )
    except CnError as exc:
        print(f"上架流程中断: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    print(f"job={result.job_id} task={result.task_id} 阶段={result.phase}")
    if result.publish_ready:
        print("套图完成,等待发布。确认无误后执行:")
        print(f"  temu-pod publish --job-id {result.job_id} --confirm-publish")
    else:
        print("任务未到待发布状态,请运行 status 查看详情。")
    return 0


def _cmd_batch(args: argparse.Namespace) -> int:
    patterns = [Path(p) for p in args.pattern]
    reports = ReportStore(db_path())
    client = _make_client()

    def show(item) -> None:
        status = "OK" if item.ok else f"失败:{item.error}"
        print(f"  [{item.pattern.name}] job={item.job_id} {status}", flush=True)

    try:
        result = run_batch(
            client,
            reports,
            goods_id=args.goods_id,
            preset_id=args.preset_id,
            pattern_paths=patterns,
            base_title=args.base_title,
            store_ids=args.store_id or None,
            title_prefix=(
                DEFAULT_TITLE_PREFIX if args.title_prefix is None else args.title_prefix
            ),
            blocked_words=list(args.blocked_word or []),
            template_ids=tuple(args.template_id or ()),
            on_item=show,
        )
    except CnError as exc:
        print(f"批次中断: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    print(
        f"批次 {result.batch_id}:成功 {result.succeeded} 件,失败 {result.failed} 件"
    )
    for item in result.items:
        if item.ok:
            print(f"  job={item.job_id} 阶段={item.phase} 发布: publish --job-id {item.job_id}")
    return 0


def _cmd_publish(args: argparse.Namespace) -> int:
    if not args.confirm_publish:
        print(
            "发布是真实对外动作,必须显式加 --confirm-publish 才会执行。",
            file=sys.stderr,
        )
        return 2

    reports = ReportStore(db_path())
    job = reports.get_job(args.job_id)
    if job is None:
        print(f"找不到 job {args.job_id}", file=sys.stderr)
        return 1
    if not job.get("task_id"):
        print(f"job {args.job_id} 还没有 taskId,不能发布", file=sys.stderr)
        return 1
    # 已上架的任务再发一次就是对同一任务重复 publish-start;平台可能报错,
    # 也可能真的重复上架,不该由一次手误决定。要重发必须显式 --force。
    if job.get("phase") == PHASE_SUCCESS and not args.force:
        print(
            f"job {args.job_id} 已经上架成功(SPU {job.get('spu_list') or '-'}),"
            "不会重复发布;确实要重发请加 --force",
            file=sys.stderr,
        )
        return 1

    client = _make_client()
    try:
        # 本地 phase 可能是旧的(上次发布等到超时,结果没落库),再按平台真实状态拦一次
        if not args.force:
            live = client.get_task_page(task_id=job["task_id"])
            live_phase = derive_phase(live[0]) if live else None
            if live_phase == PHASE_SUCCESS:
                print(
                    f"job {args.job_id} 在平台上已经上架成功,不会重复发布;"
                    "确实要重发请加 --force",
                    file=sys.stderr,
                )
                return 1
        task, items = publish_and_wait(
            client,
            reports,
            job_id=args.job_id,
            task_id=job["task_id"],
            interval_s=PUBLISH_POLL_INTERVAL_S,
        )
    except PublishUncertain as exc:
        # 请求已经发出去了:说"发布失败"会误导用户再点一次
        print(str(exc), file=sys.stderr)
        return 3
    except CnError as exc:
        print(f"发布失败: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    print(f"阶段={derive_phase(task)},子任务 {len(items)} 个")
    for item in items:
        detail = item.error_message or item.status_text
        print(f"  - {item.spu or '(无 SPU)'} {detail}")
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    """只读平台、写本地:把断线/超时后没跟上的状态补回来。绝不发布。"""
    reports = ReportStore(db_path())
    client = _make_client()
    try:
        job = sync_job(client, reports, job_id=args.job_id)
    except CnError as exc:
        print(f"核对失败: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    print(f"job={job['id']} 任务={job['task_id']} 平台阶段={job['phase'] or '-'}")
    if job.get("spu_list"):
        print(f"  SPU: {job['spu_list']}")
    return 0


def _cmd_template_build(args: argparse.Namespace) -> int:
    """场景图 → 本地模板资产;加 --upload 才真的在平台上建模板。"""
    scene = Path(args.scene)
    if not scene.is_file():
        print(f"找不到场景图: {scene}", file=sys.stderr)
        return 1
    pattern = Path(args.pattern) if args.pattern else None
    if pattern is not None and not pattern.is_file():
        print(f"找不到图案图: {pattern}", file=sys.stderr)
        return 1

    output_dir = Path(args.output) if args.output else data_dir() / "templates" / scene.stem

    try:
        built = build_local_template(
            scene,
            pattern,
            args.name,
            output_dir,
            threshold=args.threshold,
            progress=lambda message: print(f"  {message}", flush=True),
        )
    except (ImageQualityError, ValueError) as exc:
        print(f"制作模板失败: {exc}", file=sys.stderr)
        return 1

    print(f"本地资产已就绪: {built.directory}")
    print(f"  地毯四角: {built.quad}")
    for asset in built.assets:
        print(f"  - {asset.filename} ({asset.kind})")
    print("  - slice_01.json / template.psd / mockup_template_cover.png")
    print(f"先打开 {built.directory / 'preview_01.png'} 核对效果。")

    if not args.upload:
        print("\n这是 dry-run,没有上传任何东西。确认预览图没问题后加 --upload 创建模板。")
        return 0

    client = _make_client()
    try:
        result = upload_template(
            client,
            built,
            args.name,
            progress=lambda message: print(f"  {message}", flush=True),
        )
    except CnError as exc:
        # 建模板不是幂等操作,失败不重试;先查平台有没有建出来再决定
        print(f"创建模板失败: {exc}", file=sys.stderr)
        print("请先用 templates 命令核对平台上是否已经建出这个模板,不要直接重跑。", file=sys.stderr)
        return 1
    finally:
        client.close()

    print(f"\n模板已创建: {result}")
    return 0


def _cmd_template_fetch(args: argparse.Namespace) -> int:
    """系统模板 → 本地;加 --upload 才真的在自己模板库里建一份。"""
    client = _make_client()
    try:
        templates = list_system_templates(client)
    finally:
        client.close()

    ids = [int(value) for value in args.template_id]
    by_id = {int(item["templateId"]): item for item in templates}
    missing = [template_id for template_id in ids if template_id not in by_id]
    if missing:
        print(f"平台上找不到这些模板: {missing}", file=sys.stderr)
        return 1

    target_root = Path(args.output) if args.output else default_download_dir()
    downloaded = []
    for template_id in ids:
        item = by_id[template_id]
        directory = target_root / slugify(template_id, str(item["templateName"]))
        print(f"== {template_id} {item['templateName']} → {directory}", flush=True)
        try:
            result = download_template(
                item,
                directory,
                progress=lambda message: print(f"  {message}", flush=True),
            )
        except CnError as exc:
            print(f"下载失败: {exc}", file=sys.stderr)
            return 1
        downloaded.append(result)
        print(
            f"  完成: 轮播 {result.slice_count('CAROUSEL')} 片,"
            f"SKU 预览 {result.slice_count('SKU_PREVIEW')} 片",
            flush=True,
        )

    if not args.upload:
        print(f"\n已下载到 {target_root}。这是 dry-run,没有往模板库写任何东西。")
        print("确认预览图没问题后加 --upload 传到自己的模板库里。")
        return 0

    client = _make_client()
    try:
        for result in downloaded:
            print(f"== 上传 {result.template_id} {result.name}", flush=True)
            try:
                created = upload_downloaded_template(
                    client,
                    result,
                    progress=lambda message: print(f"  {message}", flush=True),
                )
            except CnError as exc:
                # 建模板不是幂等操作,失败绝不自动重试;先核对平台上有没有建出来
                print(f"创建失败: {exc}", file=sys.stderr)
                print(
                    "结果未知:请先用 templates 命令核对平台上是否已建出,不要直接重跑。",
                    file=sys.stderr,
                )
                return 1
            print(f"  返回: {created}", flush=True)
    finally:
        client.close()

    # create 接口回的是 {};模板 ID 只能从列表里认领,这里直接核对一遍
    client = _make_client()
    try:
        existing = client.list_custom_templates()
    finally:
        client.close()
    names = {template.template_name for template in existing}
    for result in downloaded:
        state = "已在模板库" if result.name in names else "没在模板库,需人工核对"
        print(f"核对 {result.template_id} {result.name}: {state}")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    reports = ReportStore(db_path())
    # 上次进程被杀时可能留下 RUNNING 的批次;启动时标 FAILED,历史页才不会假装还在跑
    stale = reports.fail_stale_batches()
    if stale:
        print(f"发现 {stale} 个上次未跑完的批次,已标记为失败")

    # 图库老命名(NNN_slug.png)→ yyyymmddNNNN.png,幂等,只在有旧文件时动手
    from temu_pod import image_gen

    renamed = image_gen.migrate_legacy_names(data_dir() / "gen_patterns")
    if renamed:
        print(f"图库命名迁移:{len(renamed)} 个文件改为 yyyymmdd+4 位序号")

    runner = BatchRunner(reports, _make_client)
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(data_dir() / "settings.db"),
        runner=runner,
        pattern_dir=data_dir() / "uploads",
        token_store=Store(db_path()),
        client_factory=_make_client,
    )
    try:
        httpd = create_server(host="127.0.0.1", port=args.port, context=context)
    except OSError as exc:
        runner.shutdown()
        print(
            f"端口 {args.port} 已经被占用(可能上一个 serve 还在跑)。"
            f"换个端口:temu-pod serve --port {args.port + 1}\n"
            f"原始错误: {exc}",
            file=sys.stderr,
        )
        return 1
    print(f"打开 http://127.0.0.1:{httpd.server_address[1]}/  (Ctrl+C 退出)", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n正在退出…")
    finally:
        httpd.server_close()
        runner.shutdown()
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    reports = ReportStore(db_path())
    if args.job_id is not None:
        jobs = [reports.get_job(args.job_id)]
        if jobs[0] is None:
            print(f"找不到 job {args.job_id}", file=sys.stderr)
            return 1
    else:
        jobs = reports.list_jobs()

    if not jobs:
        print("还没有任何记录。")
        return 0

    for job in jobs:
        print(
            f"job={job['id']} goods={job['goods_id']} preset={job['preset_id']} "
            f"task={job['task_id'] or '-'} 阶段={job['phase'] or '-'}"
        )
        print(f"  印花图: {job['picture_no'] or '-'}")
        print(f"  提交批次: {job['submit_batch_no'] or '-'}")
        if job["spu_list"]:
            print(f"  SPU: {job['spu_list']}")
        if job["error"]:
            print(f"  错误: {job['error']}")
        for event in reports.list_events(job["id"]):
            print(f"    {event['created_at']} {event['step']} {event['detail'] or ''}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="temu-pod", description="temu-pod 本地工具")
    sub = parser.add_subparsers(dest="command", required=True)

    login = sub.add_parser("login", help="从浏览器导出的 JSON 导入 token")
    login.add_argument("--token-json", required=True, help="localStorage['taojin_auth'] 导出的 JSON 文件")
    login.set_defaults(func=_cmd_login)

    goods = sub.add_parser("goods", help="查询商品的上架初始化数据(只读)")
    goods.add_argument("goods_id", type=int)
    goods.add_argument("--preset-id", type=int, default=None)
    goods.set_defaults(func=_cmd_goods)

    templates = sub.add_parser("templates", help="列出商品的系统模板与自建模板(只读)")
    templates.add_argument("goods_id", type=int)
    templates.set_defaults(func=_cmd_templates)

    run = sub.add_parser("run", help="上传图案、生成标题并提交(停在待发布)")
    run.add_argument("--goods-id", type=int, required=True)
    run.add_argument("--preset-id", type=int, required=True)
    run.add_argument("--pattern", action="append", required=True, help="印花图路径,可重复")
    run.add_argument("--base-title", required=True, help="AI 标题的基础词")
    run.add_argument("--store-id", type=int, action="append", default=None)
    run.add_argument(
        "--title-prefix",
        default=None,
        help=f"标题前缀(默认 {DEFAULT_TITLE_PREFIX};传空串表示不要前缀)",
    )
    run.add_argument(
        "--blocked-word", action="append", default=None, help="违禁词,可重复"
    )
    run.add_argument(
        "--template-id",
        type=int,
        action="append",
        default=None,
        help="套图模板 id,可重复;不传则沿用系统模板(地垫必须传自建模板)",
    )
    run.set_defaults(func=_cmd_run)

    batch = sub.add_parser("batch", help="多张图串行上架,失败项跳过继续")
    batch.add_argument("--goods-id", type=int, required=True)
    batch.add_argument("--preset-id", type=int, required=True)
    batch.add_argument("--pattern", action="append", required=True, help="印花图路径,可重复")
    batch.add_argument("--base-title", required=True, help="AI 标题的基础词")
    batch.add_argument("--store-id", type=int, action="append", default=None)
    batch.add_argument(
        "--title-prefix",
        default=None,
        help=f"标题前缀(默认 {DEFAULT_TITLE_PREFIX};传空串表示不要前缀)",
    )
    batch.add_argument("--blocked-word", action="append", default=None, help="违禁词,可重复")
    batch.add_argument(
        "--template-id",
        type=int,
        action="append",
        default=None,
        help="套图模板 id,可重复;不传则沿用系统模板(地垫必须传自建模板)",
    )
    batch.set_defaults(func=_cmd_batch)

    publish = sub.add_parser("publish", help="对已有任务执行真实发布(需 --confirm-publish)")
    publish.add_argument("--job-id", type=int, required=True)
    publish.add_argument("--confirm-publish", action="store_true")
    publish.add_argument(
        "--force", action="store_true", help="允许对已上架成功的 job 再次发布(危险)"
    )
    publish.set_defaults(func=_cmd_publish)

    status = sub.add_parser("status", help="查看任务记录")
    status.add_argument("--job-id", type=int, default=None)
    status.set_defaults(func=_cmd_status)

    sync = sub.add_parser(
        "sync", help="按平台真实状态核对本地 job(只读平台,不会发布)"
    )
    sync.add_argument("--job-id", type=int, required=True)
    sync.set_defaults(func=_cmd_sync)

    template_build = sub.add_parser(
        "template-build",
        help="用一张场景图做套图模板(默认只产出本地资产,加 --upload 才建到平台)",
    )
    template_build.add_argument("--scene", required=True, help="纯白地毯的场景图")
    template_build.add_argument("--pattern", default=None, help="样板图案,用来渲染预览图")
    template_build.add_argument("--name", required=True, help="模板名称")
    template_build.add_argument("--output", default=None, help="资产输出目录(默认 data/templates/<场景名>)")
    template_build.add_argument(
        "--threshold",
        type=int,
        default=None,
        help="纯白判定阈值(默认 240;场景偏灰时调低)",
    )
    template_build.add_argument(
        "--upload",
        action="store_true",
        help="真的上传资产并创建模板(写操作;不加只做本地 dry-run)",
    )
    template_build.set_defaults(func=_cmd_template_build)

    template_fetch = sub.add_parser(
        "template-fetch",
        help="下载系统套图模板到本地(默认只下载,加 --upload 才传进自己的模板库)",
    )
    template_fetch.add_argument(
        "--template-id",
        action="append",
        required=True,
        help="系统模板 ID,可重复传多个",
    )
    template_fetch.add_argument("--output", default=None, help="下载根目录(默认 data/templates/downloaded)")
    template_fetch.add_argument(
        "--upload",
        action="store_true",
        help="下载后上传并创建到自己模板库(写操作;不加只做本地下载)",
    )
    template_fetch.set_defaults(func=_cmd_template_fetch)

    serve = sub.add_parser("serve", help="启动本地网页(拖图、配置、历史)")
    serve.add_argument("--port", type=int, default=8765)
    serve.set_defaults(func=_cmd_serve)

    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    return args.func(args)
