"""本地 HTTP 服务:只做「解析请求 → 调函数 → 序列化结果」。

业务逻辑不写在这里。所有写操作共用三道闸:
1. 只绑定 127.0.0.1(构造时断言);
2. 写请求检查 Origin,挡住外部网页对本机服务的 CSRF;
3. 请求体大小设上限。
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, urlparse

import httpx

from temu_pod.cn_client import CnError
from temu_pod.config import PUBLIC_ASSET_BASE_URL
from temu_pod.gallery import ALLOWED_SUFFIXES
from temu_pod.models import MockupImage
from temu_pod.pipeline import PublishUncertain, publish_and_wait, sync_job
from temu_pod.settings import AppConfig, validate_config
from temu_pod.tasks import (
    PHASE_FAILED,
    PHASE_PUBLISHING,
    PHASE_SUCCESS,
    PHASE_WAIT_PUBLISH,
    derive_phase,
)

STATIC_DIR = Path(__file__).parent / "static"

MAX_JSON_BYTES = 1024 * 1024
# 传输层硬上限;业务上限(10MB)与图库一致,在读完后校验,先挡住大包再谈格式
MAX_PATTERN_BYTES = 12 * 1024 * 1024
MAX_UPLOAD_BYTES = 10 * 1024 * 1024

# 白名单查表,不做任何路径拼接,天然挡住 ../ 之类的遍历
STATIC_FILES = {"app.js", "app.css"}

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}

# 发布确认串:网页端要求 body 里精确等于它,防止误点/误拼请求
PUBLISH_CONFIRM = "PUBLISH"


@dataclass
class ServerContext:
    """web 层要用到的一切都在这里,方便测试替换。"""

    reports: Any
    settings: Any
    runner: Any = None
    static_dir: Path | None = None
    pattern_dir: Path | None = None
    client_factory: Callable[[], Any] | None = None
    # 发布后的轮询间隔;测试里调小,生产保持 5 秒
    publish_interval_s: float = 5.0
    # 缩略图代理用的只读 HTTP 客户端;测试注入 MockTransport,生产用默认
    asset_http: httpx.Client | None = None

    def make_client(self) -> Any:
        if self.client_factory is None:
            raise _ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "服务未配置平台客户端")
        return self.client_factory()

    def make_asset_http(self) -> httpx.Client:
        if self.asset_http is not None:
            return self.asset_http
        return httpx.Client(follow_redirects=True)


class _ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _job_summary(job: dict, reports: Any) -> dict:
    """列表页只需要事件条数,不需要把每条事件都带出去。"""
    return {**job, "eventCount": len(reports.list_events(job["id"]))}


class Handler(BaseHTTPRequestHandler):
    server_version = "temu-pod"
    # HTTP/1.1 才支持连接复用(前端 2s 轮询不必每次握手);所有响应都带 Content-Length,
    # 而错误路径会主动 close_connection,不留未消费的 body 给下一个请求。
    protocol_version = "HTTP/1.1"
    context: ServerContext  # 由 create_server 注入

    # ---- 基础设施 ----

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """默认会往 stderr 打每一行请求,本地工具不需要。"""

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = _json_bytes(payload)
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_error_json(self, status: int, message: str) -> None:
        self._send_json({"error": message}, status=status)

    def _send_file(self, path: Path, content_type: str) -> None:
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, body: bytes, content_type: str) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self, limit: int) -> bytes:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except ValueError:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Content-Length 不合法") from None
        if length < 0:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Content-Length 不合法")
        if length > limit:
            # 没有读完 body,这条连接不能再来下一个请求了
            self.close_connection = True
            raise _ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "请求体过大")
        return self.rfile.read(length) if length else b""

    def _read_json(self, limit: int = MAX_JSON_BYTES) -> dict:
        raw = self._read_body(limit)
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "请求体不是合法 JSON") from None
        if not isinstance(data, dict):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "请求体必须是 JSON 对象")
        return data

    def _guard_origin(self) -> None:
        """写请求必须来自本机页面。浏览器跨站请求会带 Origin,不属于这里就拒。"""
        origin = self.headers.get("Origin")
        if origin is None:
            return  # curl / 测试客户端不带 Origin,放行
        parsed = urlparse(origin)
        host = parsed.hostname or ""
        try:
            port = parsed.port
        except ValueError:
            raise _ApiError(HTTPStatus.FORBIDDEN, "请求来源不被允许") from None
        expected_port = self.server.server_address[1]
        if host not in _LOOPBACK_HOSTS or port != expected_port:
            raise _ApiError(HTTPStatus.FORBIDDEN, "请求来源不被允许")

    # ---- 路由 ----

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def do_PUT(self) -> None:  # noqa: N802
        self._dispatch("PUT")

    def _dispatch(self, method: str) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if method != "GET":
                self._guard_origin()
            route = _match(method, parsed.path)
            if route is None:
                raise _ApiError(HTTPStatus.NOT_FOUND, "没有这个接口")
            handler, params = route
            handler(self, params, query)
        except _ApiError as exc:
            self._fail(method, exc.status, exc.message)
        except CnError as exc:
            # 平台侧失败原样带出 message,方便页面上看到原因
            self._fail(method, HTTPStatus.BAD_GATEWAY, str(exc))
        except SystemExit as exc:
            # _make_client 没 token 时直接 SystemExit;它继承 BaseException,
            # 不单独接住的话处理线程会直接死掉,浏览器只看到空响应。
            self._fail(method, HTTPStatus.UNAUTHORIZED, str(exc) or "需要登录")
        except Exception as exc:  # 兜底:不能让单个请求把服务打挂
            self._fail(method, HTTPStatus.INTERNAL_SERVER_ERROR, f"服务内部错误:{exc}")

    def _fail(self, method: str, status: int, message: str) -> None:
        # 写请求可能还没消费完 body(校验在解析前失败),同连接再来请求会读到残留字节
        if method != "GET":
            self.close_connection = True
        self._send_error_json(status, message)

    # ---- 只读接口 ----

    def _get_index(self, params: dict, query: dict) -> None:
        index = (self.context.static_dir or STATIC_DIR) / "index.html"
        if not index.is_file():
            raise _ApiError(HTTPStatus.NOT_FOUND, "index.html 不存在")
        self._send_file(index, "text/html; charset=utf-8")

    def _get_static(self, params: dict, query: dict) -> None:
        name = params["name"]
        if name not in STATIC_FILES:  # 白名单
            raise _ApiError(HTTPStatus.NOT_FOUND, "静态文件不存在")
        path = (self.context.static_dir or STATIC_DIR) / name
        if not path.is_file():
            raise _ApiError(HTTPStatus.NOT_FOUND, "静态文件不存在")
        self._send_file(path, _content_type_for(name))

    def _get_config(self, params: dict, query: dict) -> None:
        self._send_json(self.context.settings.load().to_dict())

    def _get_jobs(self, params: dict, query: dict) -> None:
        jobs = self.context.reports.list_jobs(limit=_limit(query))
        self._send_json(
            {"jobs": [_job_summary(job, self.context.reports) for job in jobs]}
        )

    def _get_job(self, params: dict, query: dict) -> None:
        job_id = int(params["id"])
        job = self.context.reports.get_job(job_id)
        if job is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到 job {job_id}")
        self._send_json({"job": job, "events": self.context.reports.list_events(job_id)})

    def _get_batches(self, params: dict, query: dict) -> None:
        self._send_json(
            {"batches": self.context.reports.list_batches(limit=_limit(query))}
        )

    def _get_batch(self, params: dict, query: dict) -> None:
        batch_id = int(params["id"])
        batch = self.context.reports.get_batch(batch_id)
        if batch is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到批次 {batch_id}")
        self._send_json(
            {"batch": batch, "jobs": self.context.reports.list_jobs_of_batch(batch_id)}
        )

    def _get_goods_skus(self, params: dict, query: dict) -> None:
        """实时拉平台 SKU 列表,给配置页勾选用;只读,不落库。

        带上 ?presetId= 时会额外比对预设快照里的 SKU:平台 SKU 可能比预设多
        (地垫就是 10 个对 4 个),勾了预设里没有的会在提交前才报错,所以这里先标出来。
        """
        goods_id = int(params["goods_id"])
        preset_id = _optional_positive_int(query, "presetId")
        client = self.context.make_client()
        try:
            init = client.get_shelf_init(goods_id)
            preset_sku_ids: list[int] | None = None
            if preset_id is not None:
                preset = client.get_preset_detail(preset_id, goods_id)
                preset_sku_ids = [
                    sku_id
                    for sku_id in (
                        _sku_id_from_snapshot(item)
                        for item in (preset.sku_snapshot or {}).get("skus") or []
                    )
                    if sku_id is not None
                ]
        finally:
            client.close()

        payload_skus = []
        for sku in init.sku.skus:
            item = {
                "id": sku.id,
                "skuName": sku.sku_name,
                "supplyPrice": sku.supply_price,
                "length": sku.length,
                "width": sku.width,
                "height": sku.height,
                "weight": sku.weight,
                "specValues": [
                    {"specName": value.spec_name, "specValue": value.spec_value}
                    for value in sku.spec_values
                ],
            }
            if preset_sku_ids is not None:
                item["inPreset"] = sku.id in preset_sku_ids
            payload_skus.append(item)

        body: dict[str, Any] = {"goodsId": goods_id, "skus": payload_skus}
        if preset_sku_ids is not None:
            body["presetId"] = preset_id
            body["presetSkuIds"] = preset_sku_ids
        self._send_json(body)

    def _get_goods_templates(self, params: dict, query: dict) -> None:
        """列出这个商品可用的套图模板:系统模板 + 账号自建模板,只读。

        平台把两者分开放,网页上必须一起显示——地垫一个系统模板都没有,
        只在 shelf/init 里找的话,配置页会是一片空白。
        """
        goods_id = int(params["goods_id"])
        client = self.context.make_client()
        try:
            init = client.get_shelf_init(goods_id)
            custom = client.list_custom_templates()
        finally:
            client.close()

        items: list[dict[str, Any]] = [
            {
                "templateId": template.template_id,
                "templateName": template.template_name,
                "ownerType": template.owner_type or "ADMIN",
                "source": "SYSTEM",
                "carouselCount": sum(
                    1 for i in template.images if i.image_type == "CAROUSEL"
                ),
                "skuPreviewCount": sum(
                    1 for i in template.images if i.image_type == "SKU_PREVIEW"
                ),
            }
            for template in init.mockup_templates
        ]
        items.extend(
            {
                "templateId": template.template_id,
                "templateName": template.template_name,
                "ownerType": "MERCHANT",
                "source": "CUSTOM",
                "carouselCount": len(template.carousel.slices),
                "skuPreviewCount": len(template.sku_preview.slices) if template.sku_preview else 0,
            }
            for template in custom
        )
        self._send_json(
            {
                "goodsId": goods_id,
                "templates": items,
                # 一个都没有时,前端要明确提示「先去平台建模板」而不是静默留空
                "hasSystemTemplates": bool(init.mockup_templates),
            }
        )

    def _get_run(self, params: dict, query: dict) -> None:
        batch_id = int(params["id"])
        batch = self.context.reports.get_batch(batch_id)
        if batch is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到批次 {batch_id}")
        jobs = self.context.reports.list_jobs_of_batch(batch_id)
        self._send_json(
            {
                "batch": batch,
                "items": [_run_item(job, self.context) for job in jobs],
            }
        )

    def _get_media(self, params: dict, query: dict) -> None:
        """把 OSS 公共资源代理回本机:页面不引外网,也不碰平台 token。

        只接受图库/渲染产物的相对 objectKey(如 render-result/...jpg),逐段编码
        拼到公共 OSS 域名后原样转发;不带 Authorization 头。
        """
        key = (query.get("key") or [""])[0]
        if not _valid_object_key(key):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "图片 key 不合法")

        url = f"{PUBLIC_ASSET_BASE_URL.rstrip('/')}/" + "/".join(
            quote(segment, safe="") for segment in key.split("/")
        )
        http = self.context.make_asset_http()
        try:
            response = http.get(url)
        except httpx.HTTPError as exc:
            raise _ApiError(HTTPStatus.BAD_GATEWAY, f"取图失败:{exc}") from None
        self._send_bytes(
            response.content,
            response.headers.get("content-type", "image/jpeg"),
        )

    # ---- 写接口 ----

    def _put_config(self, params: dict, query: dict) -> None:
        config = AppConfig.from_dict(self._read_json())
        problems = validate_config(config)
        if problems:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "；".join(problems))
        self.context.settings.save(config)
        self._send_json(config.to_dict())

    def _post_patterns(self, params: dict, query: dict) -> None:
        """原始字节直传。不用 multipart:`cgi` 在 3.13 已移除,也没必要。"""
        filename = (query.get("filename") or [""])[0]
        base = _basename(filename)
        if not base:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "缺少文件名")
        if Path(base).suffix.lower() not in ALLOWED_SUFFIXES:
            raise _ApiError(
                HTTPStatus.BAD_REQUEST, "印花图仅支持 jpg、jpeg、png 格式"
            )

        body = self._read_body(MAX_PATTERN_BYTES)
        if not body:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "文件内容为空")
        if len(body) > MAX_UPLOAD_BYTES:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "印花图不能超过 10MB")

        pattern_dir = self.context.pattern_dir or Path(".")
        pattern_dir.mkdir(parents=True, exist_ok=True)
        stored = f"{uuid.uuid4().hex[:8]}-{base}"
        (pattern_dir / stored).write_bytes(body)
        self._send_json({"name": stored})

    def _post_runs(self, params: dict, query: dict) -> None:
        body = self._read_json()
        goods_id = _positive_int(body.get("goodsId"), "goodsId")
        preset_id = _positive_int(body.get("presetId"), "presetId")
        base_title = body.get("baseTitle")
        if not isinstance(base_title, str) or not base_title.strip():
            raise _ApiError(HTTPStatus.BAD_REQUEST, "baseTitle 不能为空")

        raw_patterns = body.get("patterns")
        if not isinstance(raw_patterns, list) or not raw_patterns:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "至少要有一张印花图")

        pattern_dir = self.context.pattern_dir or Path(".")
        paths: list[Path] = []
        for item in raw_patterns:
            name = item if isinstance(item, str) else ""
            # 只接受本服务自己存的文件名,不允许任何路径成分
            if not name or _basename(name) != name:
                raise _ApiError(HTTPStatus.BAD_REQUEST, f"印花图文件名不合法:{item!r}")
            path = (pattern_dir / name).resolve()
            if path.parent != pattern_dir.resolve() or not path.is_file():
                raise _ApiError(HTTPStatus.BAD_REQUEST, f"找不到已上传的印花图:{name}")
            paths.append(path)

        if self.context.runner is None:
            raise _ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "批次执行器未启动")

        config = self.context.settings.load()
        category = config.category_for(goods_id)
        store_ids = _int_tuple(body.get("storeIds"))
        if store_ids is None and category is not None and category.store_ids:
            store_ids = category.store_ids

        batch_id = self.context.runner.submit(
            goods_id=goods_id,
            preset_id=preset_id,
            base_title=base_title.strip(),
            pattern_paths=paths,
            store_ids=store_ids,
            title_prefix=config.title.prefix,
            title_suffix=config.title.suffix,
            blocked_words=config.title.blocked_words,
            sku_ids=config.sku_ids_for(goods_id),
            template_ids=config.template_ids_for(goods_id),
        )
        self._send_json({"batchId": batch_id})

    def _post_publish(self, params: dict, query: dict) -> None:
        job_id = int(params["id"])
        body = self._read_json()
        if body.get("confirm") != PUBLISH_CONFIRM:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f'发布需要 body 里 confirm="{PUBLISH_CONFIRM}"')

        job = self.context.reports.get_job(job_id)
        if job is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到 job {job_id}")
        if not job.get("task_id"):
            raise _ApiError(HTTPStatus.CONFLICT, f"job {job_id} 还没有 taskId,不能发布")
        if job.get("phase") == PHASE_SUCCESS:
            raise _ApiError(
                HTTPStatus.CONFLICT,
                f"job {job_id} 已经上架成功(SPU {job.get('spu_list') or '-'}),不会重复发布",
            )
        if job.get("phase") != PHASE_WAIT_PUBLISH:
            raise _ApiError(
                HTTPStatus.CONFLICT,
                f"job {job_id} 当前阶段是 {job.get('phase') or '未知'},还没到待发布",
            )

        client = self.context.make_client()
        try:
            # 本地 phase 可能陈旧,发布前按平台真实状态再拦一次
            live = client.get_task_page(task_id=job["task_id"])
            live_phase = derive_phase(live[0]) if live else None
            if live_phase == PHASE_SUCCESS:
                raise _ApiError(
                    HTTPStatus.CONFLICT,
                    f"job {job_id} 在平台上已经上架成功,不会重复发布",
                )
            try:
                publish_and_wait(
                    client,
                    self.context.reports,
                    job_id=job_id,
                    task_id=job["task_id"],
                    interval_s=self.context.publish_interval_s,
                )
            except PublishUncertain as exc:
                # 请求已经发出去了,平台可能已上架。别报 502「发布失败」诱导用户重发,
                # 用 409 明确表示"状态待核对",并指向 sync。
                raise _ApiError(HTTPStatus.CONFLICT, str(exc)) from None
            except CnError as exc:
                self.context.reports.record(job_id, error=str(exc))
                raise _ApiError(HTTPStatus.BAD_GATEWAY, f"发布失败:{exc}") from None
        finally:
            client.close()

        self._send_json({"job": self.context.reports.get_job(job_id)})

    def _post_sync(self, params: dict, query: dict) -> None:
        """按平台真实状态核对本地 job。只写本地库,不会发布任何东西。"""
        job_id = int(params["id"])
        job = self.context.reports.get_job(job_id)
        if job is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到 job {job_id}")
        if not job.get("task_id"):
            raise _ApiError(HTTPStatus.CONFLICT, f"job {job_id} 还没有 taskId,没有可核对的状态")

        client = self.context.make_client()
        try:
            synced = sync_job(client, self.context.reports, job_id=job_id)
        finally:
            client.close()
        self._send_json({"job": synced})


def _run_item(job: dict, context: ServerContext) -> dict:
    item = {
        "jobId": job["id"],
        "pattern": Path(job.get("pattern_path") or "").name,
        "phase": job.get("phase"),
        "error": job.get("error"),
        "pictureNo": job.get("picture_no"),
        "spu": job.get("spu_list"),
        "taskId": job.get("task_id"),
        "updatedAt": job.get("updated_at"),
    }
    events = context.reports.list_events(job["id"])
    item["steps"] = [event["step"] for event in events]
    item["events"] = events
    images = _mockup_images_for(job, context)
    if images:
        item["images"] = images
    return item


def _mockup_images_for(job: dict, context: ServerContext) -> list[dict]:
    """套图成品图集,只在渲染完成后才去平台取,供前端画缩略图。

    失败也不影响批次详情:图拿不到就少画一组缩略图,别让轮询接口崩掉。
    """
    task_id = job.get("task_id")
    phase = job.get("phase")
    if not task_id or phase not in _RENDERED_PHASES:
        return []
    client = context.make_client()
    try:
        items = client.get_publish_items(int(task_id))
    except CnError:
        return []
    finally:
        client.close()
    if not items:
        return []
    images = items[0].mockup_images or []
    if not images and items[0].preview_image_object_key:
        images = (MockupImage(items[0].preview_image_object_key, "PREVIEW", 0),)
    return [
        {
            "url": _media_url(image.object_key),
            "imageType": image.image_type,
            "sortNo": image.sort_no,
        }
        for image in images
    ]


def _media_url(object_key: str) -> str:
    """缩略图走本机代理,key 原样放进查询串,由 /api/media 负责编码。"""
    return f"/api/media?key={quote(object_key, safe='')}"


def _valid_object_key(key: str) -> bool:
    """只放行图库/渲染产物的相对 objectKey,把它当成跳板去拉任意 URL 就危险了。"""
    if not key or "\\" in key or key.startswith("/") or "://" in key or key.startswith(".."):
        return False
    # 逐段校验:不允许 .. 与空段(如 a//b),也不允许绝对路径成分
    segments = key.split("/")
    if any(segment in ("", ".", "..") for segment in segments):
        return False
    return True


# 套图已经渲染完成的阶段:这些阶段的 job 才有成品图集可看
_RENDERED_PHASES = {PHASE_WAIT_PUBLISH, PHASE_PUBLISHING, PHASE_SUCCESS, PHASE_FAILED}


def _basename(name: str) -> str:
    """Windows 和 POSIX 的分隔符都要切,不能只信 Path()."""
    return re.split(r"[\\/]", name)[-1].strip()


def _positive_int(value: Any, field: str) -> int:
    if isinstance(value, bool):
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"{field} 必须是正整数")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"{field} 必须是正整数") from None
    if number <= 0:
        raise _ApiError(HTTPStatus.BAD_REQUEST, f"{field} 必须是正整数")
    return number


def _optional_positive_int(query: dict, field: str) -> int | None:
    raw = (query.get(field) or [""])[0]
    if not raw:
        return None
    return _positive_int(raw, field)


def _sku_id_from_snapshot(item: Any) -> int | None:
    """预设快照里的 SKU 是原始 JSON,id 可能是数字也可能是字符串。"""
    if not isinstance(item, dict):
        return None
    return _positive_int_or_none(item.get("id"))


def _positive_int_or_none(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _int_tuple(value: Any) -> tuple[int, ...] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise _ApiError(HTTPStatus.BAD_REQUEST, "storeIds 必须是数组")
    out: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f"storeIds 里有不合法的 id:{item!r}")
        out.append(item)
    return tuple(out) if out else None


def _limit(query: dict, default: int = 20) -> int:
    try:
        value = int((query.get("limit") or [str(default)])[0])
    except (TypeError, ValueError):
        return default
    return max(1, min(value, 200))


def _content_type_for(name: str) -> str:
    if name.endswith(".js"):
        return "application/javascript; charset=utf-8"
    if name.endswith(".css"):
        return "text/css; charset=utf-8"
    return "application/octet-stream"


_ROUTES: list[tuple[str, re.Pattern, str]] = [
    ("GET", re.compile(r"^/$"), "_get_index"),
    ("GET", re.compile(r"^/static/(?P<name>[^/]+)$"), "_get_static"),
    ("GET", re.compile(r"^/api/config$"), "_get_config"),
    ("GET", re.compile(r"^/api/jobs$"), "_get_jobs"),
    ("GET", re.compile(r"^/api/jobs/(?P<id>\d+)$"), "_get_job"),
    ("GET", re.compile(r"^/api/batches$"), "_get_batches"),
    ("GET", re.compile(r"^/api/batches/(?P<id>\d+)$"), "_get_batch"),
    ("GET", re.compile(r"^/api/goods/(?P<goods_id>\d+)/skus$"), "_get_goods_skus"),
    ("GET", re.compile(r"^/api/goods/(?P<goods_id>\d+)/templates$"), "_get_goods_templates"),
    ("GET", re.compile(r"^/api/runs/(?P<id>\d+)$"), "_get_run"),
    ("GET", re.compile(r"^/api/media$"), "_get_media"),
    ("PUT", re.compile(r"^/api/config$"), "_put_config"),
    ("POST", re.compile(r"^/api/patterns$"), "_post_patterns"),
    ("POST", re.compile(r"^/api/runs$"), "_post_runs"),
    ("POST", re.compile(r"^/api/jobs/(?P<id>\d+)/publish$"), "_post_publish"),
    ("POST", re.compile(r"^/api/jobs/(?P<id>\d+)/sync$"), "_post_sync"),
]


def _match(method: str, path: str):
    for route_method, pattern, method_name in _ROUTES:
        if route_method != method:
            continue
        found = pattern.match(path)
        if found is not None:
            return getattr(Handler, method_name), found.groupdict()
    return None


class _LocalHTTPServer(ThreadingHTTPServer):
    """只给本机用的服务。

    allow_reuse_address 必须关掉:Windows 上 SO_REUSEADDR 的语义不是"复用 TIME_WAIT",
    而是允许第二个进程**直接抢走**正在监听的端口。开着它,重复执行 `serve` 会"启动成功"
    却把页面接到另一个实例上,或者上一份进程悄悄接管,排查起来极其费劲。
    """

    allow_reuse_address = False


def create_server(
    *, context: ServerContext, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"只能监听本机回环地址,收到 {host!r}")

    handler_class = type("BoundHandler", (Handler,), {"context": context})
    httpd = _LocalHTTPServer((host, port), handler_class)
    httpd.daemon_threads = True
    return httpd
