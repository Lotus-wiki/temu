"""本地网页层测试:起真实 HTTP 服务(端口 0),用 httpx 当浏览器。"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from pathlib import Path

import httpx
import pytest
from helpers import _tiny_png
from test_pipeline import _scripted_client

from temu_pod.reports import ReportStore
from temu_pod.settings import SettingsStore
from temu_pod.web.server import STATIC_DIR, ServerContext, create_server


@dataclass
class Web:
    """一个跑起来的服务 + 它背后的库,测试两边都能摸。"""

    base: str
    reports: ReportStore
    settings: SettingsStore
    pattern_dir: Path
    tmp: Path


@pytest.fixture
def web(tmp_path):
    context = ServerContext(
        reports=ReportStore(tmp_path / "r.db"),
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        pattern_dir=tmp_path / "uploads",
        client_factory=lambda: _scripted_client([]),
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        yield Web(
            base=f"http://127.0.0.1:{httpd.server_address[1]}",
            reports=context.reports,
            settings=context.settings,
            pattern_dir=tmp_path / "uploads",
            tmp=tmp_path,
        )
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


# ---- 只读接口 ----


def test_config_route_returns_jit_default(web):
    body = httpx.get(f"{web.base}/api/config").json()
    assert body["title"]["prefix"] == "【JIT】"
    assert body["title"]["blockedWords"] == []
    assert body["categories"] == []


def test_index_route_serves_html(web):
    response = httpx.get(f"{web.base}/")
    assert response.status_code == 200
    assert "text/html" in response.headers["content-type"]


def test_unknown_route_is_json_404(web):
    response = httpx.get(f"{web.base}/api/nope")
    assert response.status_code == 404
    assert "error" in response.json()


def test_static_whitelists_names(tmp_path):
    """不在白名单里的名字一律 404,哪怕 static_dir 里真有这个文件。"""
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "secret.txt").write_text("x", encoding="utf-8")
    httpd = create_server(
        port=0,
        context=ServerContext(
            reports=ReportStore(tmp_path / "r.db"),
            settings=SettingsStore(tmp_path / "s.db"),
            static_dir=static_dir,
        ),
    )
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        assert httpx.get(f"{base}/static/secret.txt").status_code == 404
        assert httpx.get(f"{base}/static/nope.gif").status_code == 404
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_static_traversal_is_404(web):
    # 编码过的 ../ 不会被客户端规范化,能真的打到服务端
    assert httpx.get(f"{web.base}/static/%2e%2e/server.py").status_code == 404
    assert httpx.get(f"{web.base}/static/..%2fserver.py").status_code == 404
    assert httpx.get(f"{web.base}/static/../server.py").status_code == 404


def test_jobs_list_includes_event_count_but_not_full_events(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.add_event(job_id, "upload", "ok")
    web.reports.add_event(job_id, "title", "ok")

    body = httpx.get(f"{web.base}/api/jobs").json()
    assert body["jobs"][0]["id"] == job_id
    assert body["jobs"][0]["eventCount"] == 2
    assert "events" not in body["jobs"][0]


def test_jobs_list_respects_limit(web):
    for _ in range(3):
        web.reports.create_job(96, 1208, "p.png")
    assert len(httpx.get(f"{web.base}/api/jobs", params={"limit": 2}).json()["jobs"]) == 2


def test_job_detail_returns_events(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.add_event(job_id, "upload", "ok")

    body = httpx.get(f"{web.base}/api/jobs/{job_id}").json()
    assert body["job"]["id"] == job_id
    assert [event["step"] for event in body["events"]] == ["upload"]


def test_job_detail_missing_is_404(web):
    assert httpx.get(f"{web.base}/api/jobs/999").status_code == 404


def test_batches_list_and_detail(web):
    batch_id = web.reports.create_batch(96, 1208, "x", total=2)
    web.reports.create_job(96, 1208, "a.png", batch_id=batch_id)
    web.reports.create_job(96, 1208, "b.png", batch_id=batch_id)

    listing = httpx.get(f"{web.base}/api/batches").json()
    assert listing["batches"][0]["id"] == batch_id

    detail = httpx.get(f"{web.base}/api/batches/{batch_id}").json()
    assert detail["batch"]["total"] == 2
    assert len(detail["jobs"]) == 2
    assert httpx.get(f"{web.base}/api/batches/999").status_code == 404


def test_goods_skus_lists_platform_skus(web):
    """配置页勾选用:列出平台已有 SKU,不做任何写操作。"""
    body = httpx.get(f"{web.base}/api/goods/96/skus").json()
    assert body["goodsId"] == 96
    assert [sku["id"] for sku in body["skus"]] == [330]
    sku = body["skus"][0]
    assert sku["skuName"] == "22cmX15cm"
    assert sku["specValues"][0]["specValue"] == "22cmX15cm"


# ---- 安全闸 ----


def test_write_from_foreign_origin_is_403(web):
    response = httpx.post(
        f"{web.base}/api/config",
        json={},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403


def test_write_from_local_origin_passes_origin_gate(web):
    """本机同端口的写请求不该被 Origin 闸误伤(路由不存在则是 404)。"""
    response = httpx.post(
        f"{web.base}/api/nope",
        json={},
        headers={"Origin": web.base},
    )
    assert response.status_code == 404


def test_write_from_same_host_wrong_port_is_403(web):
    response = httpx.post(
        f"{web.base}/api/nope",
        json={},
        headers={"Origin": "http://127.0.0.1:1"},
    )
    assert response.status_code == 403


def test_server_refuses_non_loopback_host(tmp_path):
    with pytest.raises(ValueError, match="回环"):
        create_server(
            host="0.0.0.0",
            port=0,
            context=ServerContext(
                reports=ReportStore(tmp_path / "r.db"),
                settings=SettingsStore(tmp_path / "s.db"),
            ),
        )


def test_responses_never_leak_tokens(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, phase="WAIT_PUBLISH", task_id=20562)
    for path in ("/api/config", "/api/jobs", f"/api/jobs/{job_id}", "/api/batches"):
        text = httpx.get(f"{web.base}{path}").text
        assert "access_token" not in text
        assert "Bearer" not in text
