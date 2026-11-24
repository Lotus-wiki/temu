"""测试全局夹具:屏蔽系统代理(Windows 注册表里的 Internet Settings)。

本机测试服务(127.0.0.1 随机端口)的请求一旦被导去用户的系统代理
(如 127.0.0.1:8800),代理开关/规则变化就会让测试随机 ReadError。
测试全部 stub 了外网调用,不需要代理,统一关掉保确定性。

注意:httpx 是 `from urllib.request import getproxies` 直接绑定引用的,
patch urllib.request 属性不生效,必须 patch httpx._utils.getproxies。
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _no_system_proxy(monkeypatch):
    monkeypatch.setattr("httpx._utils.getproxies", lambda: {})
