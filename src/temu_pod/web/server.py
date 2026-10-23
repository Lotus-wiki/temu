"""本地 HTTP 服务:只做「解析请求 → 调函数 → 序列化结果」。

业务逻辑不写在这里。所有写操作共用三道闸:
1. 只绑定 127.0.0.1(构造时断言);
2. 写请求检查 Origin,挡住外部网页对本机服务的 CSRF;
3. 请求体大小设上限。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from temu_pod.cn_client import CnError

STATIC_DIR = Path(__file__).parent / "static"

MAX_JSON_BYTES = 1024 * 1024
MAX_PATTERN_BYTES = 12 * 1024 * 1024

# 白名单查表,不做任何路径拼接,天然挡住 ../ 之类的遍历
STATIC_FILES = {"app.js", "app.css", "favicon.svg"}

_LOOPBACK_HOSTS = {"127.0.0.1", "localhost"}


@dataclass
class ServerContext:
    """web 层要用到的一切都在这里,方便测试替换。"""

    reports: Any
    settings: Any
    runner: Any = None
    static_dir: Path | None = None
    pattern_dir: Path | None = None
    client_factory: Callable[[], Any] | None = None

    def make_client(self) -> Any:
        if self.client_factory is None:
            raise _ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "服务未配置平台客户端")
        return self.client_factory()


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

    def _read_body(self, limit: int) -> bytes:
        raw_length = self.headers.get("Content-Length")
        try:
            length = int(raw_length or 0)
        except ValueError:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Content-Length 不合法") from None
        if length < 0:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "Content-Length 不合法")
        if length > limit:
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
            self._send_error_json(exc.status, exc.message)
        except CnError as exc:
            # 平台侧失败原样带出 message,方便页面上看到原因
            self._send_error_json(HTTPStatus.BAD_GATEWAY, str(exc))
        except Exception as exc:  # 兜底:不能让单个请求把服务打挂
            self._send_error_json(HTTPStatus.INTERNAL_SERVER_ERROR, f"服务内部错误:{exc}")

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
        """实时拉平台 SKU 列表,给配置页勾选用;只读,不落库。"""
        goods_id = int(params["goods_id"])
        client = self.context.make_client()
        try:
            init = client.get_shelf_init(goods_id)
        finally:
            client.close()
        self._send_json(
            {
                "goodsId": goods_id,
                "skus": [
                    {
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
                    for sku in init.sku.skus
                ],
            }
        )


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
    if name.endswith(".svg"):
        return "image/svg+xml"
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
]


def _match(method: str, path: str):
    for route_method, pattern, method_name in _ROUTES:
        if route_method != method:
            continue
        found = pattern.match(path)
        if found is not None:
            return getattr(Handler, method_name), found.groupdict()
    return None


def create_server(
    *, context: ServerContext, host: str = "127.0.0.1", port: int = 8765
) -> ThreadingHTTPServer:
    if host not in _LOOPBACK_HOSTS:
        raise ValueError(f"只能监听本机回环地址,收到 {host!r}")

    handler_class = type("BoundHandler", (Handler,), {"context": context})
    httpd = ThreadingHTTPServer((host, port), handler_class)
    httpd.daemon_threads = True
    return httpd
