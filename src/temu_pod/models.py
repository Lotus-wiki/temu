"""平台响应模型与解析函数。

约定:字段缺失或非法一律降级为 None / 空集合,不抛异常(除了 token 缺失),
因为平台接口的字段会随品类变化。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

# epoch 超过这个量级就当作毫秒
_MILLIS_THRESHOLD = 10**11


def parse_expiry(value: object) -> datetime | None:
    """把 ISO 8601 字符串 / epoch 秒 / epoch 毫秒统一解析为 UTC aware datetime。"""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        seconds = value / 1000 if abs(value) > _MILLIS_THRESHOLD else value
        try:
            return datetime.fromtimestamp(seconds, timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    return None


@dataclass(frozen=True)
class Tokens:
    access_token: str
    refresh_token: str
    access_expires_at: datetime | None = None
    refresh_expires_at: datetime | None = None


def tokens_from_browser_json(data: dict) -> Tokens:
    """解析浏览器 localStorage["taojin_auth"] 的内容(也接受 snake_case)。"""
    access = data.get("accessToken") or data.get("access_token") or ""
    refresh = data.get("refreshToken") or data.get("refresh_token") or ""
    if not access or not refresh:
        raise ValueError("缺少 accessToken 或 refreshToken")
    return Tokens(
        access_token=str(access),
        refresh_token=str(refresh),
        access_expires_at=parse_expiry(
            data.get("accessTokenExpiresAt", data.get("access_expires_at"))
        ),
        refresh_expires_at=parse_expiry(
            data.get("refreshTokenExpiresAt", data.get("refresh_expires_at"))
        ),
    )
