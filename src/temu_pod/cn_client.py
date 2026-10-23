"""淘金出海 .cn 平台 HTTP 客户端:认证、响应信封、错误处理。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Callable

import httpx

from temu_pod.config import API_BASE_URL
from temu_pod.models import (
    PresetDetail,
    PresetSummary,
    ShelfInit,
    Tokens,
    parse_expiry,
    parse_preset_detail,
    parse_preset_page,
    parse_shelf_init,
)

_TIMEOUT = httpx.Timeout(60.0)

# 到期前多久主动刷新
_REFRESH_MARGIN = timedelta(seconds=60)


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
    ) -> Any:
        is_read = method.lower() in ("get", "head")
        if self._tokens is None and not is_read:
            raise AuthRequired("写操作需要登录")

        if self._needs_refresh():
            self.refresh()

        try:
            return self._send(method, path, params=params, json=json)
        except CnError as exc:
            if exc.code != 401 or self._tokens is None:
                raise
        # 401: 刷新一次后重试一次,刷新失败抛 AuthRequired
        self.refresh()
        return self._send(method, path, params=params, json=json)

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
    ) -> Any:
        headers: dict[str, str] = {}
        if self._tokens is not None:
            headers["Authorization"] = f"Bearer {self._tokens.access_token}"

        response = self._http.request(
            method,
            f"{self._base_url}{path}",
            params=params,
            json=json,
            headers=headers,
            timeout=_TIMEOUT,
        )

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
