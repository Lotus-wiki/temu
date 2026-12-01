"""本地 HTTP 服务:只做「解析请求 → 调函数 → 序列化结果」。

业务逻辑不写在这里。所有写操作共用三道闸:
1. 只绑定 127.0.0.1(构造时断言);
2. 写请求检查 Origin,挡住外部网页对本机服务的 CSRF;
3. 请求体大小设上限。
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, quote, unquote, urlparse

import httpx

from temu_pod import gen_pipeline, image_gen
from temu_pod.cn_client import CnError
from temu_pod.config import PUBLIC_ASSET_BASE_URL, data_dir
from temu_pod.gallery import ALLOWED_SUFFIXES
from temu_pod.models import MockupImage, tokens_from_browser_json
from temu_pod.pipeline import PublishUncertain, publish_and_wait, sync_job
from temu_pod.settings import (
    DEFAULT_ARCHETYPES,
    DEFAULT_BUCKETS,
    AppConfig,
    GenTheme,
    ImageProvider,
    validate_config,
)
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

# 网页登录写 token 用的账号名,与 CLI `_DEFAULT_ACCOUNT` 保持一致
_DEFAULT_ACCOUNT = "default"


@dataclass
class ServerContext:
    """web 层要用到的一切都在这里,方便测试替换。"""

    reports: Any
    settings: Any
    runner: Any = None
    static_dir: Path | None = None
    pattern_dir: Path | None = None
    # AI 文生图产物根目录;None 用默认 data/gen_patterns
    gen_dir: Path | None = None
    # cn 站 token 存储(Store);None 表示本上下文不支持网页登录
    token_store: Any = None
    # 流水线 run 状态根目录;None 用默认 data/gen_pipeline
    pipeline_dir: Path | None = None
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
        body = _json_bytes({"error": message})
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        # 错误路径都会关连接(可能还没读完 body,防残留字节);必须明确告诉客户端
        # Connection: close,否则 keep-alive 的客户端会把下一个请求发进一条
        # 服务端即将关闭的连接,只看到「Server disconnected without a response」。
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path: Path, content_type: str) -> None:
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # 页面/JS/CSS 迭代快,必须让浏览器每次校验,否则新旧 HTML/JS 混跑
        # 会出现「按钮消失/页面假死」这类灵异问题
        self.send_header("Cache-Control", "no-cache")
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
        body = self.rfile.read(length) if length else b""
        # _fail 会按 Content-Length 补读剩余字节;已读多少必须记账,否则把
        # 已经消费过的 body 再读一遍,阻塞到客户端超时。
        self._body_consumed = len(body)
        return body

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

    def do_DELETE(self) -> None:  # noqa: N802
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        self._body_consumed = 0  # keep-alive 下 handler 复用,上一请求的计数必须清零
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
        # 写请求可能还没消费完 body(校验在解析前失败),同连接再来请求会读到残留字节。
        # 直接关连接在 Windows 上容易触发 RST,客户端连这条错误响应都收不到(收一堆
        # ReadError);先把 body 读完再回错误、再关连接,客户端就能稳定拿到 4xx。
        if method != "GET":
            self._drain_body()
            self.close_connection = True
        self._send_error_json(status, message)

    def _drain_body(self) -> None:
        """尽力把未读的请求体读完,让客户端能稳定收到错误响应再关连接。

        客户端可能已经把连接关了(或 keep-alive 复用时流状态不干净),这里任何
        异常都吞掉:drain 只是优化,绝不能因为它让错误响应发不出去。
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
            remaining = max(0, length - getattr(self, "_body_consumed", 0))
            while remaining > 0:
                chunk = self.rfile.read(min(remaining, 65536))
                if not chunk:
                    break
                remaining -= len(chunk)
        except (OSError, ValueError):
            pass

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

    # ---- AI 文生图:服务商配置 / 生成 / 产物管理 ----

    def _get_providers(self, params: dict, query: dict) -> None:
        """列表给页面用,key 一律脱敏,绝不外泄原文。"""
        config = self.context.settings.load()
        self._send_json({"providers": [_provider_dict(p) for p in config.image_providers]})

    def _get_archetypes(self, params: dict, query: dict) -> None:
        config = self.context.settings.load()
        archetypes = config.gen_archetypes or DEFAULT_ARCHETYPES
        self._send_json({"archetypes": [a.__dict__ for a in archetypes]})

    def _put_archetypes(self, params: dict, query: dict) -> None:
        body = self._read_json()
        raw = body.get("archetypes")
        if not isinstance(raw, list) or not raw:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "archetypes 必须是非空数组")
        archetypes = AppConfig._archetypes_from(raw)  # noqa: SLF001
        config = replace(self.context.settings.load(), gen_archetypes=archetypes)
        problems = validate_config(config)
        if problems:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "；".join(problems))
        self.context.settings.save(config)
        self._send_json({"archetypes": [a.__dict__ for a in config.gen_archetypes]})

    def _get_slot_pools(self, params: dict, query: dict) -> None:
        config = self.context.settings.load()
        pools = gen_pipeline.active_pools(config)
        self._send_json(
            {
                kind: [{"en": en, "cn": cn} for en, cn in terms]
                for kind, terms in pools.items()
            }
        )

    def _put_slot_pools(self, params: dict, query: dict) -> None:
        body = self._read_json()
        current = self.context.settings.load()
        if body.get("reset") is True:
            # 恢复内置默认:清空自定义,active_pools 自然回退
            config = replace(
                current, gen_styles=(), gen_compositions=(), gen_colors=(), gen_fonts=()
            )
            self.context.settings.save(config)
            pools = gen_pipeline.active_pools(config)
            self._send_json(
                {
                    kind: [{"en": en, "cn": cn} for en, cn in terms]
                    for kind, terms in pools.items()
                }
            )
            return

        def parse(kind: str) -> tuple | None:
            raw = body.get(kind)
            if raw is None:
                return None  # 没传 = 不动
            if not isinstance(raw, list) or not raw:
                raise _ApiError(HTTPStatus.BAD_REQUEST, f"{kind} 必须是非空数组")
            terms = AppConfig._slot_terms_from(raw)  # noqa: SLF001
            if len(terms) != len(raw):
                raise _ApiError(HTTPStatus.BAD_REQUEST, f"{kind} 里有缺英文的词条")
            return terms

        updates: dict = {}
        for kind, field in (
            ("styles", "gen_styles"),
            ("compositions", "gen_compositions"),
            ("colors", "gen_colors"),
            ("fonts", "gen_fonts"),
        ):
            terms = parse(kind)
            if terms is not None:
                updates[field] = terms
        config = replace(current, **updates)
        problems = validate_config(config)
        if problems:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "；".join(problems))
        self.context.settings.save(config)
        pools = gen_pipeline.active_pools(config)
        self._send_json(
            {
                kind: [{"en": en, "cn": cn} for en, cn in terms]
                for kind, terms in pools.items()
            }
        )

    def _get_gen_buckets(self, params: dict, query: dict) -> None:
        config = self.context.settings.load()
        buckets = config.gen_buckets or DEFAULT_BUCKETS
        self._send_json({"buckets": [b.__dict__ for b in buckets]})

    def _put_gen_buckets(self, params: dict, query: dict) -> None:
        body = self._read_json()
        raw = body.get("buckets")
        if not isinstance(raw, list) or not raw:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "buckets 必须是非空数组")
        buckets = AppConfig._gen_buckets_from(raw)  # noqa: SLF001
        config = replace(self.context.settings.load(), gen_buckets=buckets)
        problems = validate_config(config)
        if problems:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "；".join(problems))
        self.context.settings.save(config)
        self._send_json({"buckets": [b.__dict__ for b in config.gen_buckets]})

    def _get_gen_prompts(self, params: dict, query: dict) -> None:
        config = self.context.settings.load()
        self._send_json({"prompts": list(config.gen_prompts)})

    def _put_gen_prompts(self, params: dict, query: dict) -> None:
        body = self._read_json()
        raw = body.get("prompts")
        if not isinstance(raw, list):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "prompts 必须是数组")
        config = replace(
            self.context.settings.load(),
            gen_prompts=AppConfig._gen_prompts_from(raw),  # noqa: SLF001
        )
        problems = validate_config(config)
        if problems:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "；".join(problems))
        self.context.settings.save(config)
        self._send_json({"prompts": list(config.gen_prompts)})

    def _put_providers(self, params: dict, query: dict) -> None:
        body = self._read_json()
        raw = body.get("providers")
        if not isinstance(raw, list):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "providers 必须是数组")

        current = self.context.settings.load()
        merged: list[ImageProvider] = []
        for item in raw:
            if not isinstance(item, dict):
                raise _ApiError(HTTPStatus.BAD_REQUEST, "服务商配置必须是对象")
            name = str(item.get("name") or "").strip()
            if not name:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "服务商名称不能为空")
            base_url = str(item.get("baseUrl") or ImageProvider.base_url)
            model = str(item.get("model") or ImageProvider.model)
            enabled = item.get("enabled") is not False
            api_key = str(item.get("apiKey") or "")
            chat_model = str(item.get("chatModel") or "")
            existing = current.provider_for(name)
            # 脱敏值或空串 = 「没改」,保留库里的原 key
            if existing is not None and (not api_key or api_key == _mask_key(existing.api_key)):
                api_key = existing.api_key
            merged.append(
                ImageProvider(
                    name=name,
                    base_url=base_url,
                    model=model,
                    api_key=api_key,
                    enabled=enabled,
                    chat_model=chat_model,
                )
            )

        config = replace(current, image_providers=tuple(merged))
        problems = validate_config(config)
        if problems:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "；".join(problems))
        self.context.settings.save(config)
        self._send_json({"providers": [_provider_dict(p) for p in config.image_providers]})

    def _post_generate(self, params: dict, query: dict) -> None:
        body = self._read_json()
        prompt = body.get("prompt")
        if not isinstance(prompt, str) or not prompt.strip():
            raise _ApiError(HTTPStatus.BAD_REQUEST, "prompt 不能为空")
        raw_count = body.get("count", 1)
        try:
            count = int(raw_count)
        except (TypeError, ValueError):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "count 必须是正整数") from None
        if count < 1:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "count 必须是正整数")
        # 间隔秒数:默认守服务商 RPM,用户可以自己调(429 有重试兜底)
        raw_interval = body.get("interval", image_gen.REQUEST_INTERVAL)
        try:
            interval_s = float(raw_interval)
        except (TypeError, ValueError):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "interval 必须是 0-600 的数字") from None
        if not (0 <= interval_s <= 600):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "interval 必须是 0-600 的数字")
        # 尺寸:新参 tier+ratio;老参 size("1536x1024"/"2496x1664")兼容映射到 3:2
        tier = body.get("tier")
        ratio = body.get("ratio")
        if body.get("size") and not tier:
            legacy = {"1536x1024": "1K", "2496x1664": "2K"}
            tier = legacy.get(str(body["size"]))
            ratio = "3:2"
            if tier is None:
                raise _ApiError(HTTPStatus.BAD_REQUEST, f"size 只支持 {'、'.join(legacy)}(收到 {body['size']!r})")
        tier = str(tier or "1K")
        ratio = str(ratio or "3:2")

        config = self.context.settings.load()
        name = body.get("provider")
        if name:
            provider = config.provider_for(str(name))
            if provider is None or not provider.enabled:
                raise _ApiError(HTTPStatus.BAD_REQUEST, f"找不到启用的服务商:{name}")
        else:
            enabled = [p for p in config.image_providers if p.enabled]
            if not enabled:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "还没有配置 AI 生成服务商")
            provider = enabled[0]

        # 差异化注入:同一 prompt 批量生成容易收敛成一张脸,每张注入随机风格变体;
        # style 参数 = 生成页「风格点选」,固定画风、构图/色调仍随机
        pools = gen_pipeline.active_pools(config)
        style_names = [en for en, _ in pools["styles"]]
        style = str(body.get("style") or "random")
        if style != "random" and style not in style_names:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f"风格必须是 random 或 {'、'.join(style_names)}")
        font = str(body.get("font") or "")
        font_names = [en for en, _ in pools["fonts"]]
        if font and font not in font_names:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f"字体必须是 {'、'.join(font_names)} 之一")
        vary = style != "random" or bool(body.get("vary"))
        full_bleed = bool(body.get("fullBleed"))

        try:
            generator = image_gen.make_generator(provider, tier, ratio)
        except ValueError as exc:
            raise _ApiError(HTTPStatus.BAD_REQUEST, str(exc)) from None
        out_dir = image_gen.output_dir(_gen_root(self.context))
        base_prompt = prompt.strip()

        ref_b64: str | None = None
        ref_name = body.get("refImage")
        if ref_name:
            ref_path = _ref_image_path(self.context, {"name": str(ref_name)})
            ref_b64 = base64.b64encode(ref_path.read_bytes()).decode()

        def final_prompt() -> str:
            if style != "random":
                prompt = image_gen.vary_prompt(base_prompt, full_bleed, style=style, pools=pools)
            elif vary:
                prompt = image_gen.vary_prompt(base_prompt, full_bleed, pools=pools)
            else:
                parts = [base_prompt]
                if full_bleed:
                    parts.append(image_gen.FULL_BLEED_MODIFIER)
                parts.append(image_gen.FLAT_2D_MODIFIER)
                parts.append(image_gen.NO_WHITE_BG_MODIFIER)
                prompt = ", ".join(parts)
            if font:
                prompt = f"{prompt}, text rendered in {font}"
            return prompt

        if count == 1:
            # 单张保持原语义:失败 502 / 质检不过 400,页面能直接拿到错误
            record = self._generate_one(provider, generator, final_prompt(), out_dir, ref_b64)
            if record["status"] == "failed":
                raise _ApiError(HTTPStatus.BAD_GATEWAY, record["error"])
            if record["status"] == "rejected":
                raise _ApiError(HTTPStatus.BAD_REQUEST, "质检不过:" + "、".join(record["problems"]))
            self._send_json(record)
            return

        # 多张:逐张跑,单张失败不拖垮整批;每张的状态都在 records 里
        records = []
        for index in range(count):
            record = self._generate_one(provider, generator, final_prompt(), out_dir, ref_b64)
            records.append(record)
            print(f"[generate {index + 1}/{count}] {record['status']} {record.get('file') or record.get('error') or record.get('problems')}", flush=True)
            if index < count - 1:
                time.sleep(interval_s)
        self._send_json({"records": records})

    def _generate_one(
        self,
        provider: ImageProvider,
        generator: Any,
        prompt: str,
        out_dir: Path,
        ref_b64: str | None = None,
    ) -> dict:
        result = generator.generate(prompt, ref_b64)
        record: dict[str, Any] = {
            "prompt": prompt,
            "provider": provider.name,
            "model": provider.model,
            "size": generator.size,
            "createdAt": datetime.now(timezone.utc).isoformat(),
            "attempts": result.attempts,
        }
        if ref_b64:
            record["refImage"] = True
        if not result.ok:
            record.update(status="failed", error=result.error)
            image_gen.append_manifest(out_dir, record)
            return record

        problems = image_gen.check_image(result.png_bytes, generator.expected_size)
        if problems:
            record.update(status="rejected", problems=problems)
            # 原始图留 quarantine,方便事后看废片长什么样
            quarantine = out_dir / "quarantine"
            quarantine.mkdir(exist_ok=True)
            raw = quarantine / f"{image_gen.next_index(out_dir):03d}_{image_gen.slugify(prompt, 'gen')}.png"
            raw.write_bytes(result.png_bytes)
            record["quarantine"] = raw.name
            image_gen.append_manifest(out_dir, record)
            return record

        path = out_dir / image_gen.new_file_name(out_dir.name, image_gen.next_index(out_dir))
        path.write_bytes(result.png_bytes)
        record.update(
            status="ok",
            file=path.name,
            url=f"/api/gen-files/{out_dir.name}/{path.name}",
            bytes=len(result.png_bytes),
        )
        image_gen.append_manifest(out_dir, record)
        return record

    def _get_gen_files(self, params: dict, query: dict) -> None:
        self._send_json({"files": image_gen.list_files(_gen_root(self.context))})

    def _get_gen_file(self, params: dict, query: dict) -> None:
        path = _gen_file_path(self.context, params)
        self._send_file(path, "image/png")

    def _delete_gen_file(self, params: dict, query: dict) -> None:
        path = _gen_file_path(self.context, params)
        path.unlink()
        self._send_json({"deleted": path.name})

    # ---- AI 生成:参考图(图生图裂变的输入) ----

    def _post_ref_image(self, params: dict, query: dict) -> None:
        """原始字节上传,存 gen_root/_refs/;生成时按名字引用,不重复传图。"""
        filename = (query.get("filename") or [""])[0]
        base = _basename(filename)
        if not base:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "缺少文件名")
        if Path(base).suffix.lower() not in ALLOWED_SUFFIXES:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "参考图仅支持 jpg、jpeg、png 格式")
        body = self._read_body(MAX_PATTERN_BYTES)
        if not body:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "文件内容为空")
        if len(body) > MAX_UPLOAD_BYTES:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "参考图不能超过 10MB")

        refs_dir = _refs_root(self.context)
        refs_dir.mkdir(parents=True, exist_ok=True)
        stored = f"{uuid.uuid4().hex[:8]}-{base}"
        (refs_dir / stored).write_bytes(body)
        self._send_json({"name": stored})

    def _get_ref_images(self, params: dict, query: dict) -> None:
        refs_dir = _refs_root(self.context)
        items: list[dict] = []
        if refs_dir.is_dir():
            for path in sorted(refs_dir.iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
                if not path.is_file():
                    continue
                record: dict[str, Any] = {
                    "name": path.name,
                    "url": f"/api/ref-images/{quote(path.name)}",
                    "bytes": path.stat().st_size,
                }
                try:
                    from PIL import Image

                    with Image.open(path) as image:
                        record["width"], record["height"] = image.size
                except Exception:
                    pass
                items.append(record)
        self._send_json({"refs": items})

    def _get_ref_image(self, params: dict, query: dict) -> None:
        path = _ref_image_path(self.context, params)
        self._send_file(path, "image/png")

    def _delete_ref_image(self, params: dict, query: dict) -> None:
        path = _ref_image_path(self.context, params)
        path.unlink()
        self._send_json({"deleted": path.name})

    # ---- AI 生成:流水线(主题 → 主体 → 6 槽量产) ----

    def _pick_gen_provider(self) -> ImageProvider:
        config = self.context.settings.load()
        enabled = [p for p in config.image_providers if p.enabled]
        if not enabled:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "还没有配置 AI 生成服务商")
        # 流水线要用文本+图像双能力:同名 key 下 agnes 天然双模态,
        # 优先挑名字/域名像 agnes 的;挑不到再退回第一个启用的。
        for provider in enabled:
            if "agnes" in f"{provider.name} {provider.base_url}".lower():
                return provider
        return enabled[0]

    def _pipeline_root(self) -> Path:
        return self.context.pipeline_dir or data_dir()

    def _load_pipeline_run(self, run_id: str) -> dict:
        try:
            return gen_pipeline.load_run(self._pipeline_root(), run_id)
        except ValueError as exc:
            raise _ApiError(HTTPStatus.NOT_FOUND, str(exc)) from None

    def _post_pipeline_runs(self, params: dict, query: dict) -> None:
        body = self._read_json()
        seed = str(body.get("seed") or "").strip()
        ref_b64: str | None = None
        ref_name = body.get("refImage")
        if ref_name:
            ref_path = _ref_image_path(self.context, {"name": str(ref_name)})
            ref_b64 = base64.b64encode(ref_path.read_bytes()).decode()
        provider = self._pick_gen_provider()
        mode = str(body.get("mode") or ("free" if (seed or ref_b64) else "buckets"))
        run = gen_pipeline.create_run(
            self._pipeline_root(), seed, auto=bool(body.get("auto"))
        )
        run["mode"] = mode
        run["refImage"] = bool(ref_b64)

        if mode == "buckets":
            total = _positive_int(body.get("total", 12), "total")
            if total > 60:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "total 最多 60")
            config = self.context.settings.load()
            buckets = [b.__dict__ for b in (config.gen_buckets or DEFAULT_BUCKETS)]
            buckets = [b for b in buckets if b.get("enabled", True)]
            if not buckets:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "没有启用的内容翼")
            allocation = gen_pipeline.allocate_themes(buckets, total)
            run["buckets"] = buckets
            run["allocation"] = allocation
            errors = []
            proposed = []
            for bucket in buckets:
                count = allocation.get(bucket["code"], 0)
                if not count:
                    continue
                outcome = gen_pipeline.brainstorm_bucket_themes(provider, bucket, count)
                if outcome["error"]:
                    errors.append(f"{bucket['name']}:{outcome['error']}")
                proposed.extend(outcome["themes"])
            run["proposedThemesError"] = "；".join(errors) if errors else None
            if run["auto"]:
                gen_pipeline.confirm_themes(run, proposed)
            else:
                run["proposedThemes"] = proposed
        else:
            if not seed and not ref_b64:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "自由模式下 seed 和参考图至少要有一个")
            outcome = gen_pipeline.brainstorm_themes(provider, run["seed"], ref_b64=ref_b64)
            run["proposedThemesError"] = outcome["error"]
            if run["auto"]:
                gen_pipeline.confirm_themes(run, outcome["themes"])
            else:
                run["proposedThemes"] = outcome["themes"]
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json(run)

    def _get_pipeline_run(self, params: dict, query: dict) -> None:
        self._send_json(self._load_pipeline_run(str(params.get("id") or "")))

    def _post_pipeline_themes(self, params: dict, query: dict) -> None:
        body = self._read_json()
        raw = body.get("themes")
        if not isinstance(raw, list) or not raw:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "themes 必须是非空数组")
        run = self._load_pipeline_run(str(params.get("id") or ""))
        gen_pipeline.confirm_themes(run, raw)
        # 确认的主题并入主题库(按名去重),成为持久资产
        config = self.context.settings.load()
        existing = {t.name for t in config.gen_themes}
        next_id = max((t.id for t in config.gen_themes), default=0) + 1
        added = [
            GenTheme(id=next_id + i, name=t["name"], prompt=t["prompt"])
            for i, t in enumerate(run["themes"])
            if t["name"] not in existing
        ]
        if added:
            self.context.settings.save(
                replace(config, gen_themes=tuple(config.gen_themes) + tuple(added))
            )
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json(run)

    def _post_pipeline_subjects_brainstorm(self, params: dict, query: dict) -> None:
        body = self._read_json()
        theme_id = _positive_int(body.get("themeId"), "themeId")
        run = self._load_pipeline_run(str(params.get("id") or ""))
        theme = next((t for t in run["themes"] if t["id"] == theme_id), None)
        if theme is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到主题 {theme_id}")
        config = self.context.settings.load()
        theme = dict(theme)
        for bucket in run.get("buckets") or []:
            if bucket.get("code") == theme.get("bucket"):
                theme["scope"] = bucket.get("scope")
                break
        result = gen_pipeline.brainstorm_subjects(
            self._pick_gen_provider(), theme, config.title.blocked_words
        )
        run.setdefault("proposedSubjects", {})[str(theme_id)] = result
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json(result)

    def _post_pipeline_subjects_expand(self, params: dict, query: dict) -> None:
        """按原型展开:对指定主题,用全部启用原型各展开一次,返回分组结果。"""
        body = self._read_json()
        theme_id = _positive_int(body.get("themeId"), "themeId")
        run = self._load_pipeline_run(str(params.get("id") or ""))
        theme = next((t for t in run["themes"] if t["id"] == theme_id), None)
        if theme is None:
            raise _ApiError(HTTPStatus.NOT_FOUND, f"找不到主题 {theme_id}")
        config = self.context.settings.load()
        archetypes = [a.__dict__ for a in (config.gen_archetypes or DEFAULT_ARCHETYPES)]
        archetypes = [a for a in archetypes if a.get("enabled", True)]
        if not archetypes:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "没有启用的原型")
        provider = self._pick_gen_provider()
        per = max(1, round(6 / len(archetypes)))  # 每主题约 6 个主体,按原型数均分
        groups = []
        for archetype in archetypes:
            outcome = gen_pipeline.expand_subjects(
                provider, theme, archetype, per, config.title.blocked_words
            )
            for subject in outcome["subjects"]:
                subject["archetypeName"] = archetype["name"]
                subject["variants"] = archetype["variants"]
                subject["crafts"] = list(archetype.get("crafts") or [])
            groups.append(
                {
                    "archetype": archetype["code"],
                    "archetypeName": archetype["name"],
                    "subjects": outcome["subjects"],
                    "rejected": outcome["rejected"],
                    "error": outcome.get("error"),
                }
            )
        run.setdefault("proposedSubjects", {})[str(theme_id)] = groups
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json({"groups": groups})

    def _post_pipeline_subjects(self, params: dict, query: dict) -> None:
        body = self._read_json()
        raw = body.get("subjects")
        if not isinstance(raw, list) or not raw:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "subjects 必须是非空数组")
        run = self._load_pipeline_run(str(params.get("id") or ""))
        # 前端只传 name/prompt/themeId/master,补上 themeName 快照
        names = {t["id"]: t["name"] for t in run["themes"]}
        for item in raw:
            if isinstance(item, dict):
                item["themeName"] = names.get(int(item.get("themeId") or 0), "")
        gen_pipeline.confirm_subjects(run, raw)
        # 默认用内置 6 槽:词库 2.0 实验证明「构造性多样」(6 工艺 x 6 镜头 x 6 色彩)
        # 比 LLM 按主题配槽更能拉开同主体的 6 张;要微调就用页面上的槽位卡片编辑。
        pools = gen_pipeline.active_pools(self.context.settings.load())
        run["styleSlots"] = [dict(slot) for slot in gen_pipeline.GLOBAL_SLOTS]
        for slot in run["styleSlots"]:
            slot["label"] = gen_pipeline.slot_label(slot, pools)
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json(run)

    def _post_pipeline_mass(self, params: dict, query: dict) -> None:
        run = self._load_pipeline_run(str(params.get("id") or ""))
        if run.get("massRunning"):
            self._send_json({"started": False, "reason": "已经在跑了"})
            return
        if not run.get("styleSlots") or not run.get("subjects"):
            raise _ApiError(HTTPStatus.CONFLICT, "主体或风格槽还没准备好,不能量产")
        provider = self._pick_gen_provider()
        run["massRunning"] = True
        run.pop("stopRequested", None)
        run.pop("massError", None)
        gen_pipeline.save_run(self._pipeline_root(), run)
        root = self._pipeline_root()
        gen_root = _gen_root(self.context)
        # 停止按钮要能碰到线程手里的同一份 run:挂到模块级注册表
        _ACTIVE_RUNS[run["runId"]] = run

        def work() -> None:
            try:
                gen_pipeline.run_mass(
                    gen_root,
                    provider,
                    run,
                    save=lambda r: gen_pipeline.save_run(root, r),
                )
            except Exception as exc:  # 线程里没人接住:落状态文件,别让 run 假死
                run["massRunning"] = False
                run["massError"] = str(exc)
                gen_pipeline.save_run(root, run)
            finally:
                _ACTIVE_RUNS.pop(run["runId"], None)

        threading.Thread(target=work, daemon=True).start()
        self._send_json({"started": True})

    def _post_pipeline_stop(self, params: dict, query: dict) -> None:
        """取消量产:给运行中的线程置停止标志,已完成的槽保留可续跑。"""
        run_id = str(params.get("id") or "")
        run = _ACTIVE_RUNS.get(run_id)
        if run is None:
            raise _ApiError(HTTPStatus.CONFLICT, "这个 run 没有在跑,无需停止")
        run["stopRequested"] = True
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json({"stopping": True})

    def _post_pipeline_slots(self, params: dict, query: dict) -> None:
        """量产前改风格槽:卡片点选/自定义的结果整单保存。"""
        body = self._read_json()
        run = self._load_pipeline_run(str(params.get("id") or ""))
        if run.get("massRunning"):
            raise _ApiError(HTTPStatus.CONFLICT, "量产进行中,不能改风格槽")
        pools = gen_pipeline.active_pools(self.context.settings.load())
        slots = gen_pipeline.normalize_slots_input(body.get("slots"), pools)
        if slots is None:
            raise _ApiError(HTTPStatus.BAD_REQUEST, "风格槽不合法:每项含 style/composition/color,共 1-12 个")
        run["styleSlots"] = slots
        for slot in slots:
            slot["label"] = gen_pipeline.slot_label(slot, pools)
        # 主体上旧的槽位进度与新槽数可能对不上:清掉未开始的,保留已完成文件不动
        for subject in run["subjects"]:
            subject["slots"] = {
                k: v for k, v in subject.get("slots", {}).items() if v.get("status") == "ok"
            }
        gen_pipeline.save_run(self._pipeline_root(), run)
        self._send_json(run)

    # ---- 风格槽示例图(每画风一张,懒生成,本机缓存) ----

    def _get_style_examples(self, params: dict, query: dict) -> None:
        examples_dir = _examples_root(self.context)
        pools = gen_pipeline.active_pools(self.context.settings.load())
        items = []
        missing = []
        for style, cn in pools["styles"]:
            name = gen_pipeline.style_example_name(style)
            ready = (examples_dir / name).is_file()
            if not ready:
                missing.append(style)
            items.append(
                {
                    "style": style,
                    "label": cn,
                    "url": f"/api/pipeline/style-examples/{name}",
                    "ready": ready,
                }
            )
        if missing:
            _ensure_examples(self.context, self._pick_gen_provider(), missing)
        self._send_json({"examples": items, "allReady": not missing})

    def _get_font_examples(self, params: dict, query: dict) -> None:
        examples_dir = _examples_root(self.context)
        pools = gen_pipeline.active_pools(self.context.settings.load())
        items = []
        missing = []
        for font, cn in pools["fonts"]:
            name = gen_pipeline.font_example_name(font)
            ready = (examples_dir / name).is_file()
            if not ready:
                missing.append(font)
            items.append(
                {
                    "font": font,
                    "label": cn,
                    "url": f"/api/pipeline/style-examples/{name}",
                    "ready": ready,
                }
            )
        if missing:
            _ensure_font_examples(self.context, self._pick_gen_provider(), missing)
        self._send_json({"examples": items, "allReady": not missing})

    def _get_style_example(self, params: dict, query: dict) -> None:
        name = params.get("name") or ""
        if not re.fullmatch(r"(\d+-|x-|font-)[0-9a-z-]+\.png", name):
            raise _ApiError(HTTPStatus.BAD_REQUEST, "示例图文件名不合法")
        path = _examples_root(self.context) / name
        if not path.is_file():
            raise _ApiError(HTTPStatus.NOT_FOUND, "示例图还没生成好")
        self._send_file(path, "image/png")

    # ---- cn 站登录(与 CLI `temu-pod login` 同一存储) ----

    def _get_login(self, params: dict, query: dict) -> None:
        store = self.context.token_store
        tokens = store.load_tokens(_DEFAULT_ACCOUNT) if store is not None else None
        if tokens is None:
            self._send_json({"loggedIn": False})
            return
        self._send_json(
            {
                "loggedIn": True,
                "accessExpiresAt": tokens.access_expires_at.isoformat()
                if tokens.access_expires_at
                else None,
                "refreshExpiresAt": tokens.refresh_expires_at.isoformat()
                if tokens.refresh_expires_at
                else None,
            }
        )

    def _post_login(self, params: dict, query: dict) -> None:
        store = self.context.token_store
        if store is None:
            raise _ApiError(HTTPStatus.SERVICE_UNAVAILABLE, "这个服务没有配置 token 存储")
        body = self._read_json()
        raw = body.get("tokenJson")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raise _ApiError(HTTPStatus.BAD_REQUEST, "tokenJson 不是合法 JSON") from None
        try:
            tokens = tokens_from_browser_json(raw)
        except ValueError as exc:
            raise _ApiError(HTTPStatus.BAD_REQUEST, f"token 内容不合法:{exc}") from None
        store.save_tokens(_DEFAULT_ACCOUNT, tokens)
        # 只回状态,绝不回显凭据
        self._send_json({"saved": True})

    # ---- 写接口 ----

    def _put_config(self, params: dict, query: dict) -> None:
        raw = self._read_json()
        config = AppConfig.from_dict(raw)
        if (
            "imageProviders" not in raw
            or "genPrompts" not in raw
            or "genThemes" not in raw
            or "genBuckets" not in raw
            or "genStyles" not in raw
            or "genCompositions" not in raw
            or "genColors" not in raw
            or "genArchetypes" not in raw
        ):
            # 旧前端/手写的保存不带这几段:保留库里现有的,别顺手把 key 和提示词抹掉
            existing = self.context.settings.load()
            config = replace(
                config,
                image_providers=existing.image_providers
                if "imageProviders" not in raw
                else config.image_providers,
                gen_prompts=existing.gen_prompts if "genPrompts" not in raw else config.gen_prompts,
                gen_themes=existing.gen_themes if "genThemes" not in raw else config.gen_themes,
                gen_buckets=existing.gen_buckets if "genBuckets" not in raw else config.gen_buckets,
                gen_styles=existing.gen_styles if "genStyles" not in raw else config.gen_styles,
                gen_compositions=existing.gen_compositions
                if "genCompositions" not in raw
                else config.gen_compositions,
                gen_colors=existing.gen_colors if "genColors" not in raw else config.gen_colors,
                gen_archetypes=existing.gen_archetypes
                if "genArchetypes" not in raw
                else config.gen_archetypes,
            )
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


def _mask_key(api_key: str) -> str:
    """给页面看的脱敏值;原样提交回来会被当成「没改」。"""
    if len(api_key) > 8:
        return f"{api_key[:3]}***{api_key[-4:]}"
    return "***" if api_key else ""


def _provider_dict(provider: ImageProvider) -> dict:
    return {
        "name": provider.name,
        "baseUrl": provider.base_url,
        "model": provider.model,
        "apiKey": _mask_key(provider.api_key),
        "hasKey": bool(provider.api_key),
        "enabled": provider.enabled,
        "chatModel": provider.chat_model,
    }


def _gen_root(context: ServerContext) -> Path:
    return context.gen_dir or data_dir() / "gen_patterns"


def _gen_file_path(context: ServerContext, params: dict) -> Path:
    """白名单式校验:日期目录 8 位数字、文件名 NNN_slug.png,不做任何路径拼接。"""
    date = params.get("date") or ""
    name = params.get("name") or ""
    if not re.fullmatch(r"\d{8}", date) or not image_gen.GEN_FILE_RE.match(name):
        raise _ApiError(HTTPStatus.BAD_REQUEST, "文件路径不合法")
    path = (_gen_root(context) / date / name).resolve()
    root = _gen_root(context).resolve()
    if path.parent.parent != root or not path.is_file():
        raise _ApiError(HTTPStatus.NOT_FOUND, "找不到这个文件")
    return path


def _refs_root(context: ServerContext) -> Path:
    return _gen_root(context) / "_refs"


# 正在量产的 run 注册表:停止按钮与 worker 线程共享同一份 dict
_ACTIVE_RUNS: dict[str, dict] = {}

# 示例图生成中的防重标志
_EXAMPLES_BUSY = False


def _examples_root(context: ServerContext) -> Path:
    root = (context.pipeline_dir or data_dir()) / "gen_pipeline" / "examples"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _ensure_font_examples(context: ServerContext, provider: ImageProvider, missing: list[str]) -> None:
    """字体示例图懒生成(与画风示例同机制)。"""
    global _EXAMPLES_BUSY
    if _EXAMPLES_BUSY:
        return
    _EXAMPLES_BUSY = True
    out_dir = _examples_root(context)

    def work() -> None:
        global _EXAMPLES_BUSY
        try:
            generator = image_gen.make_generator(provider)
            for font in missing:
                path = out_dir / gen_pipeline.font_example_name(font)
                if path.is_file():
                    continue
                result = generator.generate(gen_pipeline.font_example_prompt(font))
                if result.ok and not image_gen.check_image(result.png_bytes, generator.expected_size):
                    path.write_bytes(result.png_bytes)
        finally:
            _EXAMPLES_BUSY = False

    threading.Thread(target=work, daemon=True).start()


def _ensure_examples(context: ServerContext, provider: ImageProvider, missing: list[str]) -> None:
    """缺示例图时后台逐张补(真实图像接口),生成完文件就在;重复调用自动跳过。"""
    global _EXAMPLES_BUSY
    if _EXAMPLES_BUSY:
        return
    _EXAMPLES_BUSY = True
    out_dir = _examples_root(context)

    def work() -> None:
        global _EXAMPLES_BUSY
        try:
            generator = image_gen.make_generator(provider)
            for style in missing:
                path = out_dir / gen_pipeline.style_example_name(style)
                if path.is_file():
                    continue
                result = generator.generate(gen_pipeline.style_example_prompt(style))
                if result.ok and not image_gen.check_image(result.png_bytes, generator.expected_size):
                    path.write_bytes(result.png_bytes)
        finally:
            _EXAMPLES_BUSY = False

    threading.Thread(target=work, daemon=True).start()


def _ref_image_path(context: ServerContext, params: dict) -> Path:
    """参考图文件名 = uuid8 前缀 + 原名;不含分隔符和 ..,按白名单查表。

    中文名在 URL 里是百分号编码,先解码再校验:%2f 解码成 /、%2e%2e 解码成 ..
    都会被正则和显式检查拦住。
    """
    name = unquote(str(params.get("name") or ""))
    if not re.fullmatch(r"[0-9a-f]{8}-[^\\/]+", name) or ".." in name:
        raise _ApiError(HTTPStatus.BAD_REQUEST, "参考图文件名不合法")
    path = (_refs_root(context) / name).resolve()
    if path.parent != _refs_root(context).resolve() or not path.is_file():
        raise _ApiError(HTTPStatus.NOT_FOUND, "找不到这张参考图")
    return path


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
    ("GET", re.compile(r"^/api/providers$"), "_get_providers"),
    ("GET", re.compile(r"^/api/gen-prompts$"), "_get_gen_prompts"),
    ("GET", re.compile(r"^/api/gen-buckets$"), "_get_gen_buckets"),
    ("GET", re.compile(r"^/api/gen-slot-pools$"), "_get_slot_pools"),
    ("GET", re.compile(r"^/api/gen-archetypes$"), "_get_archetypes"),
    ("GET", re.compile(r"^/api/ref-images$"), "_get_ref_images"),
    ("GET", re.compile(r"^/api/ref-images/(?P<name>[^/]+)$"), "_get_ref_image"),
    ("GET", re.compile(r"^/api/login$"), "_get_login"),
    ("GET", re.compile(r"^/api/gen-files$"), "_get_gen_files"),
    ("GET", re.compile(r"^/api/gen-files/(?P<date>\d{8})/(?P<name>[^/]+)$"), "_get_gen_file"),
    ("PUT", re.compile(r"^/api/config$"), "_put_config"),
    ("PUT", re.compile(r"^/api/providers$"), "_put_providers"),
    ("PUT", re.compile(r"^/api/gen-prompts$"), "_put_gen_prompts"),
    ("PUT", re.compile(r"^/api/gen-buckets$"), "_put_gen_buckets"),
    ("PUT", re.compile(r"^/api/gen-slot-pools$"), "_put_slot_pools"),
    ("PUT", re.compile(r"^/api/gen-archetypes$"), "_put_archetypes"),
    ("POST", re.compile(r"^/api/login$"), "_post_login"),
    ("POST", re.compile(r"^/api/ref-images$"), "_post_ref_image"),
    ("POST", re.compile(r"^/api/generate$"), "_post_generate"),
    ("POST", re.compile(r"^/api/pipeline/runs$"), "_post_pipeline_runs"),
    ("GET", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)$"), "_get_pipeline_run"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/themes$"), "_post_pipeline_themes"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/subjects/brainstorm$"), "_post_pipeline_subjects_brainstorm"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/subjects/expand$"), "_post_pipeline_subjects_expand"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/subjects$"), "_post_pipeline_subjects"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/mass$"), "_post_pipeline_mass"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/stop$"), "_post_pipeline_stop"),
    ("POST", re.compile(r"^/api/pipeline/runs/(?P<id>[\w-]+)/slots$"), "_post_pipeline_slots"),
    ("GET", re.compile(r"^/api/pipeline/style-examples$"), "_get_style_examples"),
    ("GET", re.compile(r"^/api/pipeline/font-examples$"), "_get_font_examples"),
    ("GET", re.compile(r"^/api/pipeline/style-examples/(?P<name>[\w.-]+\.png)$"), "_get_style_example"),
    ("DELETE", re.compile(r"^/api/gen-files/(?P<date>\d{8})/(?P<name>[^/]+)$"), "_delete_gen_file"),
    ("DELETE", re.compile(r"^/api/ref-images/(?P<name>[^/]+)$"), "_delete_ref_image"),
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
