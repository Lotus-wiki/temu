"""淘金出海 .cn 平台 HTTP 客户端:认证、响应信封、错误处理。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from temu_pod.config import API_BASE_URL
from temu_pod.models import (
    CustomTemplateRef,
    GalleryImage,
    GoodsDetail,
    PresetDetail,
    PresetSummary,
    PublishItem,
    ShelfInit,
    TaskRecord,
    TitleRow,
    Tokens,
    UploadToken,
    parse_confirm_result,
    parse_custom_templates,
    parse_expiry,
    parse_goods_detail,
    parse_preset_detail,
    parse_preset_page,
    parse_publish_items,
    parse_shelf_init,
    parse_submit_result,
    parse_task_page,
    parse_title_rows,
    parse_upload_tokens,
)

_TIMEOUT = httpx.Timeout(60.0)
# 标题生成与提交在前端都是 180s,AI 生成慢,不能套用默认 60s
_LONG_TIMEOUT = httpx.Timeout(180.0)

# 到期前多久主动刷新
_REFRESH_MARGIN = timedelta(seconds=60)

# 通用文件上传:平台前端一批 100 个、并发 10(见 mockupTemplateUpload 的 fl/Gd)
_UPLOAD_BATCH_SIZE = 100
_UPLOAD_CONCURRENCY = 10


def _file_descriptor(item: dict, scene_code: str, biz_type: str) -> dict:
    return {
        "sceneCode": scene_code,
        "fileName": item["name"],
        "fileSize": len(item["content"]),
        "contentType": item.get("content_type") or "application/octet-stream",
        "bizType": biz_type,
    }


class CnError(Exception):
    def __init__(self, code: int, message: str, trace_id: str | None = None) -> None:
        self.code = code
        self.message = message
        self.trace_id = trace_id
        suffix = f"(code={code}" + (f", traceId={trace_id})" if trace_id else ")")
        super().__init__(f"{message} {suffix}")


class AuthRequired(CnError):
    def __init__(self, message: str = "需要登录") -> None:
        super().__init__(401, message)


class NetworkError(CnError):
    """连接中断 / 超时 / DNS 失败。

    继承 CnError 是为了让上层只写一处 except;code 固定 0——请求可能已经在服务端
    生效了,这个错误**不代表操作失败**,调用方不能据此重发写请求。
    """

    def __init__(self, message: str) -> None:
        super().__init__(0, f"网络错误:{message}")


def _parse_code(value: Any) -> int | None:
    """信封里的 code 可能是数字也可能是字符串,统一转 int;转不了返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def _error_from_response(response: httpx.Response) -> CnError:
    """HTTP >= 400 时尽量保留服务端信封里的 code/message/traceId。"""
    payload: Any = None
    try:
        payload = response.json()
    except ValueError:
        payload = None

    code = response.status_code
    message = f"HTTP {response.status_code}"
    trace_id = None
    if isinstance(payload, dict):
        parsed = _parse_code(payload.get("code"))
        if parsed is not None and parsed != 0:
            code = parsed
        if payload.get("message"):
            message = str(payload["message"])
        trace_id = payload.get("traceId")

    if response.status_code == 401 or code == 401:
        return AuthRequired(message)
    return CnError(code, message, trace_id)


class CnClient:
    def __init__(
        self,
        base_url: str = API_BASE_URL,
        http: httpx.Client | None = None,
        tokens: Tokens | None = None,
        on_tokens: Callable[[Tokens], None] | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._http = http or httpx.Client(timeout=_TIMEOUT)
        self._tokens = tokens
        self._on_tokens = on_tokens

    def close(self) -> None:
        self._http.close()

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
        timeout: httpx.Timeout | None = None,
    ) -> Any:
        is_read = method.lower() in ("get", "head")
        if self._tokens is None and not is_read:
            raise AuthRequired("写操作需要登录")

        if self._needs_refresh():
            self.refresh()

        try:
            return self._send(method, path, params=params, json=json, timeout=timeout)
        except CnError as exc:
            if exc.code != 401 or self._tokens is None:
                raise
        # 401: 刷新一次后重试一次,刷新失败抛 AuthRequired
        self.refresh()
        return self._send(method, path, params=params, json=json, timeout=timeout)

    def _needs_refresh(self) -> bool:
        if self._tokens is None or self._tokens.access_expires_at is None:
            return False
        return self._tokens.access_expires_at - _REFRESH_MARGIN <= datetime.now(timezone.utc)

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict | None,
        json: dict | None,
        timeout: httpx.Timeout | None = None,
    ) -> Any:
        headers: dict[str, str] = {}
        if self._tokens is not None:
            headers["Authorization"] = f"Bearer {self._tokens.access_token}"

        try:
            response = self._http.request(
                method,
                f"{self._base_url}{path}",
                params=params,
                json=json,
                headers=headers,
                timeout=timeout or _TIMEOUT,
            )
        except httpx.HTTPError as exc:
            # 连接被重置 / 超时。请求可能已经到达服务端,不能当成"没发出去"。
            raise NetworkError(f"{method} {path} — {exc}") from exc

        if response.status_code >= 400:
            raise _error_from_response(response)

        try:
            payload = response.json()
        except ValueError:
            raise CnError(response.status_code, "响应非 JSON") from None

        if not isinstance(payload, dict):
            raise CnError(response.status_code, "响应非对象,无法解析")

        code = _parse_code(payload.get("code"))
        if code != 0:
            raise CnError(
                code if code is not None else -1,
                str(payload.get("message") or "请求失败"),
                payload.get("traceId"),
            )
        return payload.get("data")

    def refresh(self) -> Tokens:
        """用 refreshToken 换新 token;失败抛 AuthRequired。"""
        if self._tokens is None or not self._tokens.refresh_token:
            raise AuthRequired("没有 refreshToken,请重新登录")

        try:
            data = self._send("POST", "/auth/refresh", params=None, json={
                "refreshToken": self._tokens.refresh_token,
            })
        except CnError as exc:
            raise AuthRequired(f"token 续期失败: {exc.message}") from exc

        if not isinstance(data, dict):
            raise AuthRequired("token 续期响应缺少数据")

        new_tokens = Tokens(
            access_token=str(data.get("accessToken") or self._tokens.access_token),
            refresh_token=str(data.get("refreshToken") or self._tokens.refresh_token),
            # 服务端没给到期时间就置 None(视为未知),不能回退旧值 —— 旧值早已过期,
            # 回退会让每个请求都触发一次续期。
            access_expires_at=parse_expiry(data.get("accessTokenExpiresAt")),
            refresh_expires_at=parse_expiry(data.get("refreshTokenExpiresAt")),
        )
        self._tokens = new_tokens
        if self._on_tokens is not None:
            self._on_tokens(new_tokens)
        return new_tokens

    # ---- 只读业务方法 ----

    def get_shelf_init(self, goods_id: int) -> ShelfInit:
        data = self.request("GET", "/merchant/selection/shelf/init", params={"goodsId": goods_id})
        return parse_shelf_init(data or {})

    def list_presets(
        self, goods_id: int, page_no: int = 1, page_size: int = 20
    ) -> list[PresetSummary]:
        data = self.request(
            "GET",
            "/merchant/selection/shelf/preset/page",
            params={"goodsId": goods_id, "pageNo": page_no, "pageSize": page_size},
        )
        return parse_preset_page(data or {})

    def get_preset_detail(self, preset_id: int, goods_id: int) -> PresetDetail:
        data = self.request(
            "GET",
            "/merchant/selection/shelf/preset/detail",
            params={"presetId": preset_id, "goodsId": goods_id},
        )
        return parse_preset_detail(data or {})

    def get_goods_detail(self, goods_id: int) -> GoodsDetail:
        data = self.request("GET", f"/goods/{goods_id}/detail")
        return parse_goods_detail(data or {})

    def list_custom_templates(self, template_name: str | None = None) -> list[CustomTemplateRef]:
        """账号自建套图模板。shelf/init 只给系统模板,**这里才是自建模板的唯一来源**。"""
        params = {"templateName": template_name} if template_name else None
        data = self.request("GET", "/merchant/mockup-templates/options", params=params)
        return parse_custom_templates(data)

    # ---- 图库上传(三段式) ----

    def get_gallery_storage(self) -> dict:
        data = self.request("GET", "/merchant/gallery/storage")
        return data if isinstance(data, dict) else {}

    def create_gallery_uploads(
        self,
        files: list[dict],
        request_no: str,
        folder_id: int = 0,
        usage: str = "SELECTION_PATTERN",
    ) -> tuple[bool, int, list[UploadToken]]:
        data = self.request(
            "POST",
            "/merchant/gallery/uploads",
            json={
                "requestNo": request_no,
                "targetFolderId": folder_id,
                "usage": usage,
                "items": files,
            },
        )
        data = data if isinstance(data, dict) else {}
        available = data.get("availableBytes")
        return (
            bool(data.get("allowed")),
            available if isinstance(available, int) else 0,
            parse_upload_tokens(data),
        )

    def put_to_oss(self, upload_url: str, content: bytes, headers: dict) -> None:
        """预签名 PUT。绝不能带 Authorization —— 那是我们平台的 token。"""
        response = self._http.put(upload_url, content=content, headers=headers or {})
        if response.status_code >= 400:
            raise CnError(response.status_code, f"OSS 上传失败: HTTP {response.status_code}")

    # ---- 通用文件上传(套图模板资产走这条) ----

    def upload_files(
        self,
        files: list[dict],
        *,
        scene_code: str,
        biz_type: str,
    ) -> list[dict]:
        """按平台三段式上传一批文件,返回与入参同序的 `[{fileId, objectKey}]`。

        每项入参:`{name, content, content_type}`。`scene_code`/`biz_type` 就是请求体里
        的 sceneCode/bizType(切片资产是 MOCKUP_TEMPLATE_ASSET / MOCKUP_TEMPLATE)。

        一次没传完不重试:OSS 是否收下由响应决定,失败就报错让人重跑,
        避免把同一份资产传成多个 objectKey。
        """
        if not files:
            return []
        if self._tokens is None:
            raise AuthRequired("写操作需要登录")

        results: list[dict] = []
        for start in range(0, len(files), _UPLOAD_BATCH_SIZE):
            batch = files[start : start + _UPLOAD_BATCH_SIZE]
            results.extend(self._upload_batch(batch, scene_code, biz_type))
        return results

    def _upload_batch(self, batch: list[dict], scene_code: str, biz_type: str) -> list[dict]:
        descriptors = [_file_descriptor(item, scene_code, biz_type) for item in batch]
        data = self.request("POST", "/common/file/upload-tokens", json={"files": descriptors})
        tokens = data if isinstance(data, list) else []
        if len(tokens) != len(batch):
            raise CnError(
                0,
                f"upload-tokens 返回 {len(tokens)} 项,与提交的 {len(batch)} 个文件对不上",
            )

        # 并发 10 是前端的行为;这里按同样的节奏,避免大批量时把 OSS 打满
        with ThreadPoolExecutor(max_workers=min(_UPLOAD_CONCURRENCY, len(batch))) as pool:
            futures = [
                pool.submit(
                    self._put_one, item, token, scene_code
                )
                for item, token in zip(batch, tokens)
            ]
            for future in futures:
                future.result()

        confirmed = [
            {
                **descriptor,
                "objectKey": token.get("objectKey"),
                "fileId": token.get("fileId"),
            }
            for descriptor, token in zip(descriptors, tokens)
        ]
        data = self.request("POST", "/common/file/confirms", json={"files": confirmed})
        items = data if isinstance(data, list) else []
        return [
            {
                "fileId": (items[index] or {}).get("fileId") or token.get("fileId"),
                "objectKey": (items[index] or {}).get("objectKey") or token.get("objectKey"),
            }
            if index < len(items) and isinstance(items[index], dict)
            else {"fileId": token.get("fileId"), "objectKey": token.get("objectKey")}
            for index, token in enumerate(tokens)
        ]

    def _put_one(self, item: dict, token: dict, scene_code: str) -> None:
        upload_url = str(token.get("uploadUrl") or "")
        if not upload_url:
            raise CnError(0, f"{item['name']} 没有拿到上传地址")
        headers = token.get("headers") if isinstance(token.get("headers"), dict) else {}
        try:
            response = self._http.put(upload_url, content=item["content"], headers=headers)
        except httpx.HTTPError as exc:
            raise NetworkError(f"上传 {item['name']} 时网络中断:{exc}") from exc
        if response.status_code >= 400:
            raise CnError(
                response.status_code,
                f"上传 {item['name']} 失败: OSS HTTP {response.status_code}",
            )

    def retry_failed(self, task_id: int) -> None:
        self.request("POST", "/merchant/task/retry-failed", json={"taskId": task_id})

    def delete_task(self, task_id: int) -> None:
        self.request("POST", "/merchant/task/delete", json={"taskId": task_id})

    def confirm_gallery_uploads(
        self, gallery_image_ids: list[int]
    ) -> tuple[list[GalleryImage], int]:
        data = self.request(
            "POST",
            "/merchant/gallery/uploads/confirm",
            json={"galleryImageIds": gallery_image_ids},
        )
        return parse_confirm_result(data if isinstance(data, dict) else {})

    # ---- 标题 ----

    def generate_titles(
        self,
        goods_id: int,
        pattern_images: list[GalleryImage],
        base_title: str,
        prefix: str = "",
        suffix: str = "",
        blocked_words: list[str] | None = None,
        language: str = "ZH",
    ) -> list[TitleRow]:
        data = self.request(
            "POST",
            "/merchant/selection/shelf/title/generate",
            json={
                "goodsId": goods_id,
                "titleLanguage": language,
                "patternImages": [
                    {
                        "galleryImageId": image.gallery_image_id,
                        "storeId": None,
                        "pictureNo": image.picture_no,
                    }
                    for image in pattern_images
                ],
                "baseTitle": base_title,
                "titlePrefix": prefix,
                "titleSuffix": suffix,
                "blockedWords": blocked_words or [],
            },
            timeout=_LONG_TIMEOUT,
        )
        return parse_title_rows(data if isinstance(data, dict) else {})

    # ---- 任务 ----

    def submit_task(self, payload: dict) -> tuple[str, list[int]]:
        data = self.request(
            "POST",
            "/merchant/selection/shelf/task/submit",
            json=payload,
            timeout=_LONG_TIMEOUT,
        )
        return parse_submit_result(data if isinstance(data, dict) else {})

    def get_task_page(
        self,
        tab: str = "ALL",
        page_no: int = 1,
        page_size: int = 20,
        task_id: int | None = None,
    ) -> list[TaskRecord]:
        params: dict = {
            "pageNo": page_no,
            "pageSize": page_size,
            "tab": tab,
            "platformCodes": "TEMU",
        }
        if task_id is not None:
            params["taskId"] = task_id
        data = self.request("GET", "/merchant/task/page", params=params)
        return parse_task_page(data if isinstance(data, dict) else {})

    def get_publish_items(
        self, task_id: int, page_no: int = 1, page_size: int = 50
    ) -> list[PublishItem]:
        data = self.request(
            "GET",
            "/merchant/task/publish-items",
            params={"taskId": task_id, "pageNo": page_no, "pageSize": page_size},
        )
        return parse_publish_items(data if isinstance(data, dict) else {})

    def publish_start(
        self,
        *,
        task_id: int | None = None,
        sub_task_ids: list[int] | None = None,
        confirm_publish: bool = False,
    ) -> None:
        """真实对外动作。未显式确认时先抛错,连请求都不构造。"""
        if not confirm_publish:
            raise CnError(0, "发布需要显式确认(confirm_publish=True / --confirm-publish)")
        if task_id is None and not sub_task_ids:
            raise CnError(0, "publish_start 需要 task_id 或 sub_task_ids")
        payload: dict = {}
        if task_id is not None:
            payload["taskId"] = task_id
        if sub_task_ids:
            payload["subTaskIds"] = sub_task_ids
        self.request("POST", "/merchant/task/publish-start", json=payload)

    def retry_failed(self, task_id: int) -> None:
        self.request("POST", "/merchant/task/retry-failed", json={"taskId": task_id})

    def delete_task(self, task_id: int) -> None:
        self.request("POST", "/merchant/task/delete", json={"taskId": task_id})
