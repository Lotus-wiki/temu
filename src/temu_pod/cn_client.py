"""淘金出海 .cn 平台 HTTP 客户端:认证、响应信封、错误处理。"""

from __future__ import annotations

from typing import Any, Callable

import httpx

from temu_pod.config import API_BASE_URL
from temu_pod.models import Tokens

_TIMEOUT = httpx.Timeout(60.0)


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
            raise CnError(response.status_code, f"HTTP {response.status_code}")

        try:
            payload = response.json()
        except ValueError:
            raise CnError(response.status_code, "响应非 JSON") from None

        code = payload.get("code")
        if code != 0:
            raise CnError(
                int(code) if isinstance(code, int) else -1,
                str(payload.get("message") or "请求失败"),
                payload.get("traceId"),
            )
        return payload.get("data")
