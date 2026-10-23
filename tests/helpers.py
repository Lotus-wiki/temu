"""测试公用助手:夹具读取、带假 token 的客户端、微型图片造数。"""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx

from temu_pod.cn_client import CnClient
from temu_pod.models import Tokens

FIXTURES = Path(__file__).parent / "fixtures"


def _fixture(name: str) -> dict:
    """读原始信封(含 code/data),不解包。"""
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def make_client(handler) -> CnClient:
    """带假 token 的客户端。写操作需要 token,tokens=None 会被 request() 拒绝。"""
    return CnClient(
        http=httpx.Client(transport=httpx.MockTransport(handler)),
        tokens=Tokens("test-access", "test-refresh"),
    )


# 2x2 的合法 PNG(签名与 IHDR 已校验)
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAABytg0kAAAAFElEQVR4nGP8z8Dwn4GBgYGRgYEBAAz8Af8W8C4kAAAAAElFTkSuQmCC"
)


def _tiny_png(path: Path) -> Path:
    """写一张 2x2 的合法 PNG,返回路径。"""
    path.write_bytes(_TINY_PNG)
    return path
