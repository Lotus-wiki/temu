"""本地网页层测试:起真实 HTTP 服务(端口 0),用 httpx 当浏览器。"""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import pytest
from helpers import _fixture, _tiny_png, make_client
from test_pipeline import _scripted_client

from temu_pod import image_gen
from temu_pod.config import PUBLIC_ASSET_BASE_URL
from temu_pod.reports import ReportStore
from temu_pod.settings import AppConfig, ImageProvider, SettingsStore
from temu_pod.store import Store
from temu_pod.tasks import PHASE_SUCCESS, PHASE_WAIT_PUBLISH
from temu_pod.web.runner import BatchRunner
from temu_pod.web.server import MAX_PATTERN_BYTES, STATIC_DIR, ServerContext, create_server


@dataclass
class Web:
    """一个跑起来的服务 + 它背后的库,测试两边都能摸。"""

    base: str
    reports: ReportStore
    settings: SettingsStore
    pattern_dir: Path
    gen_dir: Path
    token_store: Any
    runner: BatchRunner
    tmp: Path


@pytest.fixture
def web(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    client_factory = lambda: _scripted_client([])  # noqa: E731
    runner = BatchRunner(reports, client_factory)
    token_store = Store(tmp_path / "t.db")
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        runner=runner,
        static_dir=STATIC_DIR,
        pattern_dir=tmp_path / "uploads",
        gen_dir=tmp_path / "gen",
        token_store=token_store,
        pipeline_dir=tmp_path / "pipeline",
        client_factory=client_factory,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        yield Web(
            base=f"http://127.0.0.1:{httpd.server_address[1]}",
            reports=reports,
            settings=context.settings,
            pattern_dir=tmp_path / "uploads",
            gen_dir=tmp_path / "gen",
            token_store=token_store,
            runner=runner,
            tmp=tmp_path,
        )
    finally:
        runner.shutdown()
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


def test_frontend_assets_are_served_without_cdn(web):
    """页面必须能离线用:所有引用都指向本机,不引任何外网资源。"""
    html = httpx.get(f"{web.base}/").text
    assert '<script src="/static/app.js">' in html
    assert '<link rel="stylesheet" href="/static/app.css">' in html
    assert "http://" not in html and "https://" not in html
    assert "cdn" not in html.lower()

    for name, content_type in (("app.js", "javascript"), ("app.css", "text/css")):
        response = httpx.get(f"{web.base}/static/{name}")
        assert response.status_code == 200
        assert content_type in response.headers["content-type"]


def test_frontend_never_uses_innerhtml():
    """平台返回的标题/错误信息会进页面,只能用 textContent,拼 HTML 就有 XSS 面。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert ".innerHTML" not in source
    assert "insertAdjacentHTML" not in source
    assert "document.write" not in source


def test_frontend_keeps_unsaved_config_when_switching_tabs():
    """切走再切回来不能重新拉配置,否则用户没保存的改动会静默丢掉。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert 'if (name === "config" && state.config === null) loadConfig();' in source


def test_frontend_asks_server_which_skus_are_in_the_preset():
    """勾选面板必须带 presetId,否则平台 SKU 多于预设时看不出哪些发不出去。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "/skus?presetId=" in source
    assert "预设未包含" in source


def test_frontend_publish_sends_exact_confirm():
    """发布按钮必须带 user 确认 + 精确的 confirm 串。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert 'confirm: "PUBLISH"' in source
    assert "window.confirm(" in source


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
    assert "inPreset" not in sku  # 没传 presetId 就不做预设比对


def test_goods_skus_marks_which_are_in_the_preset(tmp_path):
    """平台有 10 个 SKU 但预设只有 4 个时,页面必须能区分,否则勾了会在提交前才报错。

    shelf/init 不读 presetId,这里用一个返回多 SKU 的夹具 + 预设夹具(1 个 SKU)
    模拟"平台 SKU 多于预设 SKU"。
    """
    init_data = _scripted_client_init()
    init_data["skuSpecs"]["skus"] = [
        *init_data["skuSpecs"]["skus"],
        {
            **init_data["skuSpecs"]["skus"][0],
            "id": 999,
            "skuName": "另一尺寸",
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/merchant/selection/shelf/init"):
            return httpx.Response(200, json={"code": 0, "data": init_data})
        if path.endswith("/merchant/selection/shelf/preset/detail"):
            return httpx.Response(200, json=_fixture_json("preset_detail.response.json"))
        raise AssertionError(f"未编排的请求:{request.url}")

    context = ServerContext(
        reports=ReportStore(tmp_path / "r.db"),
        settings=SettingsStore(tmp_path / "s.db"),
        client_factory=lambda: make_client(handler),
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        body = httpx.get(f"{base}/api/goods/96/skus", params={"presetId": 1208}).json()
        by_id = {sku["id"]: sku for sku in body["skus"]}
        assert by_id[330]["inPreset"] is True
        assert by_id[999]["inPreset"] is False
        assert body["presetSkuIds"] == [330]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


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


def test_second_server_on_same_port_is_refused(tmp_path):
    """Windows 上 SO_REUSEADDR 会让第二个实例静默抢端口:必须显式关掉并报错。"""
    context = ServerContext(
        reports=ReportStore(tmp_path / "r.db"),
        settings=SettingsStore(tmp_path / "s.db"),
    )
    first = create_server(port=0, context=context)
    port = first.server_address[1]
    try:
        with pytest.raises(OSError, match="端口"):
            create_server(port=port, context=context)
    finally:
        first.server_close()


def test_serve_command_reports_port_in_use(tmp_path, monkeypatch, capsys):
    """端口占用要给人话,不能甩一堆 traceback。"""
    from temu_pod import cli

    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))

    def busy(**_kwargs):
        raise OSError(10048, "地址已被占用")

    monkeypatch.setattr(cli, "create_server", busy)
    assert cli.main(["serve"]) == 1
    err = capsys.readouterr().err
    assert "端口" in err and "已经被占用" in err


def test_responses_never_leak_tokens(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, phase="WAIT_PUBLISH", task_id=20562)
    for path in ("/api/config", "/api/jobs", f"/api/jobs/{job_id}", "/api/batches"):
        text = httpx.get(f"{web.base}{path}").text
        assert "access_token" not in text
        assert "Bearer" not in text


# ---- Task 7:写接口 ----


def _fixture_json(name: str) -> dict:
    return _fixture(name)


def _scripted_client_init() -> dict:
    """夹具里的 shelf/init 内层 data,深拷贝后供用例改造。"""
    import copy

    return copy.deepcopy(_fixture("shelf_init.response.json")["data"])


def _poll_batch(base: str, batch_id: int, timeout_s: float = 20) -> dict:
    deadline = time.monotonic() + timeout_s
    detail: dict = {}
    while time.monotonic() < deadline:
        detail = httpx.get(f"{base}/api/runs/{batch_id}").json()
        if detail["batch"]["status"] in ("DONE", "FAILED"):
            return detail
        time.sleep(0.05)
    raise AssertionError(f"批次 {batch_id} 没在 {timeout_s}s 内跑完:{detail}")


def test_upload_pattern_then_run(web):
    png = _tiny_png(web.tmp / "图案 1.png").read_bytes()
    name = httpx.post(
        f"{web.base}/api/patterns", params={"filename": "图案 1.png"}, content=png
    ).json()["name"]
    assert name.endswith("图案 1.png")
    assert ".." not in name and "/" not in name  # 只取 basename
    assert (web.pattern_dir / name).is_file()  # 上传后保留,报告页要溯源

    batch_id = httpx.post(
        f"{web.base}/api/runs",
        json={"goodsId": 96, "presetId": 1208, "baseTitle": "化妆包", "patterns": [name]},
    ).json()["batchId"]

    detail = _poll_batch(web.base, batch_id)
    assert detail["batch"]["status"] == "DONE"
    assert detail["items"][0]["phase"] in (PHASE_WAIT_PUBLISH, PHASE_SUCCESS)
    assert detail["items"][0]["pictureNo"].startswith("TJ")


def test_two_files_one_fails_other_still_succeeds(web):
    """验收清单第 1 条:第二条失败不影响第一条。"""
    names = []
    for filename in ("一.png", "二.png"):
        names.append(
            httpx.post(
                f"{web.base}/api/patterns",
                params={"filename": filename},
                content=_tiny_png(web.tmp / filename).read_bytes(),
            ).json()["name"]
        )

    # 让第二条的标题生成失败:只对第二次标题请求返回 success=False
    state = {"n": 0}
    base_factory = web.runner._client_factory  # noqa: SLF001 - 测试里换掉底层客户端

    def failing_factory():
        client = base_factory()
        original = client.generate_titles

        def generate(*args, **kwargs):
            state["n"] += 1
            rows = original(*args, **kwargs)
            if state["n"] == 2:  # TitleRow 是 frozen,只能换新对象
                return [
                    replace(row, success=False, error_message="生成失败") for row in rows
                ]
            return rows

        client.generate_titles = generate
        return client

    web.runner._client_factory = failing_factory  # noqa: SLF001

    batch_id = httpx.post(
        f"{web.base}/api/runs",
        json={"goodsId": 96, "presetId": 1208, "baseTitle": "x", "patterns": names},
    ).json()["batchId"]
    detail = _poll_batch(web.base, batch_id)

    assert detail["batch"]["status"] == "DONE"
    assert detail["batch"]["failed"] == 1
    ok_item, bad_item = detail["items"]
    assert ok_item["phase"] in (PHASE_WAIT_PUBLISH, PHASE_SUCCESS)
    assert ok_item["error"] is None
    assert bad_item["error"]


def test_history_survives_restart(tmp_path):
    """验收清单第 2 条:刷新/重启后历史页仍能看到批次(落盘,不只存内存)。"""
    db = tmp_path / "r.db"
    reports = ReportStore(db)
    batch_id = reports.create_batch(96, 1208, "x", total=1)
    reports.create_job(96, 1208, "a.png", batch_id=batch_id)

    # 新开一个 store 实例模拟进程重启
    assert ReportStore(db).get_batch(batch_id)["id"] == batch_id


def test_upload_rejects_wrong_suffix(web):
    response = httpx.post(
        f"{web.base}/api/patterns", params={"filename": "a.gif"}, content=b"x"
    )
    assert response.status_code == 400
    assert not (web.pattern_dir / "a.gif").exists()


def test_upload_rejects_oversize_without_writing(web):
    response = httpx.post(
        f"{web.base}/api/patterns",
        params={"filename": "big.png"},
        content=b"\x00" * (MAX_PATTERN_BYTES + 1),
    )
    assert response.status_code == 413
    written = list(web.pattern_dir.glob("*")) if web.pattern_dir.exists() else []
    assert written == []


def test_upload_strips_directory_from_filename(web):
    png = _tiny_png(web.tmp / "p.png").read_bytes()
    name = httpx.post(
        f"{web.base}/api/patterns",
        params={"filename": "../../evil.png"},
        content=png,
    ).json()["name"]
    assert name.endswith("evil.png")
    assert (web.pattern_dir / name).resolve().parent == web.pattern_dir.resolve()


def test_run_requires_fields(web):
    for body in (
        {},
        {"goodsId": 96, "presetId": 1208, "baseTitle": "x"},  # 没图
        {"goodsId": 96, "presetId": 1208, "baseTitle": "x", "patterns": []},
        {"goodsId": 96, "presetId": 1208, "patterns": ["a.png"]},  # 没标题
        {"goodsId": 96, "presetId": 1208, "baseTitle": "x", "patterns": ["nope.png"]},
    ):
        assert httpx.post(f"{web.base}/api/runs", json=body).status_code == 400, body


def test_publish_requires_exact_confirm(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, phase=PHASE_WAIT_PUBLISH, task_id=20562)

    response = httpx.post(f"{web.base}/api/jobs/{job_id}/publish", json={"confirm": "yes"})
    assert response.status_code == 400
    assert web.reports.get_job(job_id)["phase"] == PHASE_WAIT_PUBLISH  # 什么都没发生


def test_publish_refuses_job_not_waiting(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, phase="MOCKUP", task_id=20562)
    response = httpx.post(
        f"{web.base}/api/jobs/{job_id}/publish", json={"confirm": "PUBLISH"}
    )
    assert response.status_code == 409


def test_publish_refuses_already_success(web):
    """与 CLI 一致:已成功的不重复发;网页端没有 --force 的入口。"""
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, phase=PHASE_SUCCESS, task_id=20562, spu_list="123")
    response = httpx.post(
        f"{web.base}/api/jobs/{job_id}/publish", json={"confirm": "PUBLISH"}
    )
    assert response.status_code == 409
    assert "已经" in response.json()["error"]


def test_publish_missing_job_is_404(web):
    response = httpx.post(f"{web.base}/api/jobs/999/publish", json={"confirm": "PUBLISH"})
    assert response.status_code == 404


def test_publish_waiting_job_succeeds(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, phase=PHASE_WAIT_PUBLISH, task_id=20562)

    response = httpx.post(
        f"{web.base}/api/jobs/{job_id}/publish", json={"confirm": "PUBLISH"}
    )
    assert response.status_code == 200
    body = response.json()
    assert body["job"]["phase"] == PHASE_SUCCESS
    assert "54573174625" in body["job"]["spu_list"]


def test_config_save_roundtrip(web):
    payload = {
        "title": {"prefix": "【JIT】", "suffix": "", "blockedWords": ["测试"]},
        "categories": [
            {"key": "化妆包", "goodsId": 96, "presetId": 1208, "storeIds": [1216], "skuIds": [330]}
        ],
    }
    response = httpx.put(f"{web.base}/api/config", json=payload)
    assert response.status_code == 200
    assert response.json()["title"]["blockedWords"] == ["测试"]

    again = httpx.get(f"{web.base}/api/config").json()
    assert again["categories"][0]["skuIds"] == [330]


def test_config_save_rejects_duplicate_goods(web):
    payload = {
        "categories": [
            {"key": "A", "goodsId": 96, "presetId": 1208},
            {"key": "B", "goodsId": 96, "presetId": 1209},
        ]
    }
    response = httpx.put(f"{web.base}/api/config", json=payload)
    assert response.status_code == 400
    assert "goodsId 96" in response.json()["error"]
    assert httpx.get(f"{web.base}/api/config").json()["categories"] == []


def test_rejected_write_does_not_poison_connection(web):
    """403 时 body 还没被读。若服务端保持连接,残留字节会被当成下一个请求。"""
    host, port = urlparse(web.base).hostname, urlparse(web.base).port
    body = json.dumps({"title": {"prefix": "x"}}).encode()
    rejected = (
        b"POST /api/config HTTP/1.1\r\n"
        + f"Host: {host}:{port}\r\n".encode()
        + b"Origin: https://evil.example\r\n"
        + b"Content-Type: application/json\r\n"
        + f"Content-Length: {len(body)}\r\n\r\n".encode()
        + body
    )
    follow_up = (
        f"GET /api/config HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n"
    ).encode()
    # 两个请求一次发出去(流水线),看服务端回几个响应
    with socket.create_connection((host, port), timeout=5) as sock:
        sock.sendall(rejected + follow_up)
        chunks = []
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
    responses = b"".join(chunks)
    assert responses.count(b"HTTP/1.1 ") == 1  # 只有 403 那条;没有拿残留字节拼出的假请求
    assert b" 403 " in responses.split(b"\r\n", 1)[0]


def test_origin_gate_covers_put(web):
    response = httpx.put(
        f"{web.base}/api/config",
        json={},
        headers={"Origin": "https://evil.example"},
    )
    assert response.status_code == 403


def test_batch_detail_via_runs_alias_is_404(web):
    """只开一个入口,避免两套语义。"""
    assert httpx.get(f"{web.base}/api/runs/999").status_code == 404


def test_run_uses_saved_config_for_title_and_sku(tmp_path):
    """网页发起批次不重复传前缀/违禁词/仓库,一律用配置中心里的值。"""
    seen: dict = {}
    client_factory = lambda: _scripted_client([], on_title=lambda body: seen.update(body))  # noqa: E731
    reports = ReportStore(tmp_path / "r.db")
    runner = BatchRunner(reports, client_factory)
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        runner=runner,
        static_dir=STATIC_DIR,
        pattern_dir=tmp_path / "uploads",
        client_factory=client_factory,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        context.settings.save(
            AppConfig.from_dict(
                {
                    "title": {"prefix": "【JIT】", "suffix": "", "blockedWords": ["促销"]},
                    "categories": [
                        {
                            "key": "化妆包",
                            "goodsId": 96,
                            "presetId": 1208,
                            "storeIds": [1216],
                            "skuIds": [330],
                        }
                    ],
                }
            )
        )
        name = httpx.post(
            f"{base}/api/patterns",
            params={"filename": "p.png"},
            content=_tiny_png(tmp_path / "p.png").read_bytes(),
        ).json()["name"]
        batch_id = httpx.post(
            f"{base}/api/runs",
            json={"goodsId": 96, "presetId": 1208, "baseTitle": "x", "patterns": [name]},
        ).json()["batchId"]
        _poll_batch(base, batch_id)
        assert seen["titlePrefix"] == "【JIT】"
        assert seen["blockedWords"] == ["促销"]
    finally:
        runner.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_run_uses_saved_config_for_templates(tmp_path):
    """配置里选的自建模板要一路进到提交体:地垫没有系统模板,选了才能发。"""
    import json as _json

    submitted: dict = {}
    init_data = _json.loads(_json.dumps(_fixture("shelf_init.response.json")["data"]))
    init_data["mockupTemplates"] = []
    init_data["goods"] = {"goodsId": 95, "goodsTitle": "0.8cm 厚 法兰绒 矩形地垫"}
    custom = _json.loads(
        (Path(__file__).parent / "fixtures" / "mockup_templates_options.response.json").read_text(
            encoding="utf-8"
        )
    )

    def factory():
        return _scripted_client(
            [],
            shelf_init_data=init_data,
            custom_templates=custom,
            on_submit=lambda body: submitted.update(body),
        )

    reports = ReportStore(tmp_path / "r.db")
    runner = BatchRunner(reports, factory)
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        runner=runner,
        static_dir=STATIC_DIR,
        pattern_dir=tmp_path / "uploads",
        client_factory=factory,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        context.settings.save(
            AppConfig.from_dict(
                {
                    "categories": [
                        {
                            "key": "地垫",
                            "goodsId": 95,
                            "presetId": 1226,
                            "templateIds": [2070],
                        }
                    ]
                }
            )
        )
        name = httpx.post(
            f"{base}/api/patterns",
            params={"filename": "p.png"},
            content=_tiny_png(tmp_path / "p.png").read_bytes(),
        ).json()["name"]
        batch_id = httpx.post(
            f"{base}/api/runs",
            json={"goodsId": 95, "presetId": 1226, "baseTitle": "地垫", "patterns": [name]},
        ).json()["batchId"]
        detail = _poll_batch(base, batch_id)

        assert detail["items"][0]["phase"] in (PHASE_WAIT_PUBLISH, PHASE_SUCCESS)
        assert [t["templateId"] for t in submitted["mockupTemplates"]] == [2070]
        assert submitted["mockupTemplates"][0]["templateKey"] == "merchant-template-2070"
    finally:
        runner.shutdown()
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_missing_token_is_401_not_dead_connection(tmp_path):
    """没登录时 _make_client 抛 SystemExit;处理线程必须回一条 JSON,而不是空响应。"""
    def no_login():
        raise SystemExit("未找到 token,请先运行 login")

    context = ServerContext(
        reports=ReportStore(tmp_path / "r.db"),
        settings=SettingsStore(tmp_path / "s.db"),
        client_factory=no_login,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        response = httpx.get(f"{base}/api/goods/96/skus")
        assert response.status_code == 401
        assert "token" in response.json()["error"]
        # 服务还活着:下一个请求照样有响应
        assert httpx.get(f"{base}/api/config").status_code == 200
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_serve_command_starts_and_stops(tmp_path, monkeypatch, capsys):
    """serve 要绑定回环、打印地址,并在 Ctrl+C 时把资源收干净。"""
    from temu_pod import cli

    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))

    captured: dict = {}

    class FakeHTTPD:
        def __init__(self, *, host, port, context):
            captured.update(host=host, port=port, context=context)
            self.server_address = (host, port)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            captured["closed"] = True

    monkeypatch.setattr(cli, "create_server", lambda **kw: FakeHTTPD(**kw))

    assert cli.main(["serve", "--port", "9999"]) == 0
    out = capsys.readouterr().out
    assert "http://127.0.0.1:9999/" in out
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 9999
    assert captured["closed"] is True
    assert captured["context"].runner is not None
    assert captured["context"].pattern_dir == tmp_path / "uploads"


def test_serve_marks_stale_running_batches(tmp_path, monkeypatch, capsys):
    from temu_pod import cli

    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))

    reports = ReportStore(tmp_path / "temu-pod.db")
    batch_id = reports.create_batch(96, 1208, "x", total=1)
    reports.update_batch(batch_id, status="RUNNING")

    class FakeHTTPD:
        def __init__(self, *, host, port, **_kw):
            self.server_address = (host, port)

        def serve_forever(self):
            raise KeyboardInterrupt

        def server_close(self):
            pass

    monkeypatch.setattr(cli, "create_server", lambda **kw: FakeHTTPD(**kw))
    cli.main(["serve"])

    assert "已标记为失败" in capsys.readouterr().out
    assert reports.get_batch(batch_id)["status"] == "FAILED"


def test_runner_shutdown_finishes_queued_batch(tmp_path):
    """关服务不能让正在跑的批次半途停下,批次状态必须落地。"""
    reports = ReportStore(tmp_path / "r.db")
    runner = BatchRunner(reports, lambda: _scripted_client([]))
    try:
        pattern = _tiny_png(tmp_path / "p.png")
        batch_id = runner.submit(
            goods_id=96, preset_id=1208, base_title="x", pattern_paths=[pattern]
        )
    finally:
        runner.shutdown(timeout=30)
    assert reports.get_batch(batch_id)["status"] == "DONE"


def test_runner_marks_batch_failed_when_login_missing(tmp_path):
    """没登录时 SystemExit 会带走工作线程;必须先把批次标 FAILED 再退。"""
    reports = ReportStore(tmp_path / "r.db")

    def no_login():
        raise SystemExit("未找到 token")

    runner = BatchRunner(reports, no_login)
    try:
        batch_id = runner.submit(
            goods_id=96,
            preset_id=1208,
            base_title="x",
            pattern_paths=[_tiny_png(tmp_path / "p.png")],
        )
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if reports.get_batch(batch_id)["status"] == "FAILED":
                break
            time.sleep(0.02)
    finally:
        runner.shutdown(timeout=10)

    assert reports.get_batch(batch_id)["status"] == "FAILED"
    # 线程还活着:下一个批次能正常跑完
    runner2 = BatchRunner(reports, lambda: _scripted_client([]))
    try:
        ok_id = runner2.submit(
            goods_id=96,
            preset_id=1208,
            base_title="x",
            pattern_paths=[_tiny_png(tmp_path / "q.png")],
        )
    finally:
        runner2.shutdown(timeout=30)
    assert reports.get_batch(ok_id)["status"] == "DONE"


# ---- 配置页:套图模板选择 ----

# 自建模板的切片靠 previewObjectKey 定位,空的会被解析器跳过
_CUSTOM_OPTIONS = [
    {
        "templateId": 2070,
        "templateName": "矩形地垫2",
        "previewObjectKey": "v2/carousel-1.png",
        "previewUrl": "https://cdn/carousel-1.png",
        "carousel": {
            "psdFileId": 3071,
            "slices": [
                {"sliceIndex": i, "sliceName": f"主图{i}", "previewObjectKey": f"v2/c{i}.png"}
                for i in (1, 2)
            ],
        },
        "skuPreview": {
            "psdFileId": 3072,
            "slices": [{"sliceIndex": 1, "sliceName": "SKU", "previewObjectKey": "v2/s1.png"}],
        },
    }
]


def _get_templates(tmp_path, *, init_data: dict, custom: list) -> dict:
    context = ServerContext(
        reports=ReportStore(tmp_path / "r.db"),
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        client_factory=lambda: _scripted_client(
            [], shelf_init_data=init_data, custom_templates=custom
        ),
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        return httpx.get(f"{base}/api/goods/{init_data['goods']['goodsId']}/templates").json()
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_goods_templates_lists_custom_when_no_system(tmp_path):
    """地垫一个系统模板都没有,配置页必须能从自建模板里选。"""
    init_data = _scripted_client_init()
    init_data["mockupTemplates"] = []
    init_data["goods"] = {"goodsId": 95, "goodsTitle": "0.8cm 厚 法兰绒 矩形地垫"}

    body = _get_templates(tmp_path, init_data=init_data, custom=_CUSTOM_OPTIONS)

    assert body["goodsId"] == 95
    assert body["hasSystemTemplates"] is False
    assert len(body["templates"]) == 1
    template = body["templates"][0]
    assert template["templateId"] == 2070
    assert template["source"] == "CUSTOM"
    assert template["ownerType"] == "MERCHANT"
    assert template["carouselCount"] == 2
    assert template["skuPreviewCount"] == 1


def test_goods_templates_lists_system_before_custom(tmp_path):
    """化妆包有系统模板;合并时系统在前,前端提示「不勾 = 沿用系统」才说得通。"""
    init_data = _scripted_client_init()

    body = _get_templates(tmp_path, init_data=init_data, custom=_CUSTOM_OPTIONS)

    assert body["hasSystemTemplates"] is True
    assert [t["source"] for t in body["templates"]] == ["SYSTEM", "CUSTOM"]
    system = body["templates"][0]
    assert system["templateId"] == 2000
    assert system["ownerType"] == "ADMIN"
    assert system["carouselCount"] == 8
    assert system["skuPreviewCount"] == 1


def test_goods_templates_empty_when_platform_has_none(tmp_path):
    """两边都空时不能只回一个空列表:hasSystemTemplates 让前端提示去平台建模板。"""
    init_data = _scripted_client_init()
    init_data["mockupTemplates"] = []

    body = _get_templates(tmp_path, init_data=init_data, custom=[])

    assert body["templates"] == []
    assert body["hasSystemTemplates"] is False


def test_frontend_asks_server_for_templates():
    """配置页要有模板勾选:只读 SKU 不够,没有模板一样发不出去。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "/templates" in source
    assert "templateIds" in source
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "template-list" in html or "templates" in html


def test_sync_route_restores_job_from_platform(tmp_path):
    """网页上的「核对」:本地停在待发布、平台其实已上架,点一下补回来。"""
    reports = ReportStore(tmp_path / "r.db")
    factory = lambda: _scripted_client([], publish_done=True)  # noqa: E731
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        client_factory=factory,
        publish_interval_s=0.01,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        job_id = reports.create_job(96, 1208, "p.png")
        reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

        response = httpx.post(f"{base}/api/jobs/{job_id}/sync")
        assert response.status_code == 200
        body = response.json()["job"]
        assert body["phase"] == PHASE_SUCCESS
        assert "54573174625" in body["spu_list"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_sync_route_is_post_only(web):
    """核对会写本地库,所以不给 GET——避免浏览器预取/误点触发。"""
    job_id = web.reports.create_job(96, 1208, "p.png")
    web.reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)
    assert httpx.get(f"{web.base}/api/jobs/{job_id}/sync").status_code == 404


def test_sync_route_requires_task_id(web):
    job_id = web.reports.create_job(96, 1208, "p.png")
    response = httpx.post(f"{web.base}/api/jobs/{job_id}/sync")
    assert response.status_code == 409
    assert "taskId" in response.json()["error"]


def test_publish_returns_unknown_result_with_409_conflict_semantics(tmp_path):
    """发布请求已发出但没等到结果:网页端不能当成普通失败(502),要给"结果未知"。"""
    reports = ReportStore(tmp_path / "r.db")
    factory = lambda: _scripted_client([], fail_task_page_after_publish=True)  # noqa: E731
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        client_factory=factory,
        publish_interval_s=0.01,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        job_id = reports.create_job(96, 1208, "p.png")
        reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

        response = httpx.post(
            f"{base}/api/jobs/{job_id}/publish", json={"confirm": "PUBLISH"}
        )
        assert response.status_code == 409
        message = response.json()["error"]
        assert "结果未知" in message
        assert "sync" in message
        # 本地状态没被误判成失败,SPU 也没伪造出来
        job = reports.get_job(job_id)
        assert job["phase"] == PHASE_WAIT_PUBLISH
        assert not job["spu_list"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_frontend_offers_sync_button_for_waiting_jobs():
    """发布结果不明时必须有一个只读的核对入口,否则用户只能盲目重发。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "/sync`" in source or "/sync\"" in source
    assert "function syncJob" in source
    assert "核对" in source


# ---- 网页工作台:运行进度 / 图集缩略图 / 暗夜模式 ----


def _serve(tmp_path, *, client_factory, reports: ReportStore | None = None):
    """起一个后台服务,测试结束时由调用方收尾。"""
    reports = reports or ReportStore(tmp_path / "r.db")
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        client_factory=client_factory,
        publish_interval_s=0.01,
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    return f"http://127.0.0.1:{httpd.server_address[1]}", httpd, thread


def test_run_items_include_job_progress_steps(web):
    """开始之后要能看出程序正在干什么:每件货带上已完成步骤与事件时间线。"""
    batch_id = web.reports.create_batch(96, 1208, "x", total=1)
    job_id = web.reports.create_job(96, 1208, "a.png", batch_id=batch_id)
    web.reports.add_event(job_id, "upload", "1 张")
    web.reports.add_event(job_id, "title", "1 张")

    detail = httpx.get(f"{web.base}/api/runs/{batch_id}").json()
    item = detail["items"][0]
    assert item["steps"] == ["upload", "title"]
    assert item["events"][-1]["step"] == "title"
    assert item["updatedAt"]


def test_run_items_include_mockup_thumbnails_once_rendered(tmp_path):
    """套图完成后把成品图集带给页面:对象 key 换成同源地址,页面不直连外网。"""
    reports = ReportStore(tmp_path / "r.db")
    base, httpd, thread = _serve(
        tmp_path, client_factory=lambda: _scripted_client([]), reports=reports
    )
    try:
        batch_id = reports.create_batch(96, 1208, "x", total=1)
        job_id = reports.create_job(96, 1208, "a.png", batch_id=batch_id)
        reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

        detail = httpx.get(f"{base}/api/runs/{batch_id}").json()
        item = detail["items"][0]
        images = item["images"]
        assert len(images) == 9  # 夹具里这个子任务渲染了 9 张
        assert all(url.startswith(f"/api/media?key=") for url in (i["url"] for i in images))
        assert [i["sortNo"] for i in images] == list(range(9))
        assert images[0]["imageType"] == "SKU_PREVIEW"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_run_items_omit_images_before_mockup(tmp_path):
    """还没套完图时不要多打一次平台接口,也不要给空图集让前端画出空架子。"""
    calls: list[str] = []
    reports = ReportStore(tmp_path / "r.db")
    base, httpd, thread = _serve(
        tmp_path, client_factory=lambda: _scripted_client(calls), reports=reports
    )
    try:
        batch_id = reports.create_batch(96, 1208, "x", total=1)
        job_id = reports.create_job(96, 1208, "a.png", batch_id=batch_id)
        reports.record(job_id, task_id=20562, phase="MOCKUP")

        detail = httpx.get(f"{base}/api/runs/{batch_id}").json()
        assert "images" not in detail["items"][0]
        assert not any("publish-items" in call for call in calls)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_media_route_proxies_public_asset_without_credentials(tmp_path):
    """缩略图走本机代理:页面不引外网,代理也只带 OSS 公共地址、不带 token。"""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, content=b"\x89PNG\r\n", headers={"content-type": "image/png"})

    reports = ReportStore(tmp_path / "r.db")
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        client_factory=lambda: _scripted_client([]),
        asset_http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        key = "render-result/20562/2276898/22475125_f7f06b0a753b.jpg"
        response = httpx.get(f"{base}/api/media", params={"key": key})
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert seen["url"] == f"{PUBLIC_ASSET_BASE_URL}/render-result/20562/2276898/22475125_f7f06b0a753b.jpg"
        assert "authorization" not in {name.lower() for name in seen["headers"]}
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_media_route_rejects_unknown_keys(tmp_path):
    """key 只允许图库/渲染产物的前缀,别把本机变成任意 URL 的跳板。"""
    reports = ReportStore(tmp_path / "r.db")
    context = ServerContext(
        reports=reports,
        settings=SettingsStore(tmp_path / "s.db"),
        static_dir=STATIC_DIR,
        client_factory=lambda: _scripted_client([]),
    )
    httpd = create_server(port=0, context=context)
    thread = threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02), daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{httpd.server_address[1]}"
        for key in ("../secret.txt", "http://evil.example/x.png", "v2/../x.png", ""):
            assert httpx.get(f"{base}/api/media", params={"key": key}).status_code in (400, 404)
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=5)


def test_frontend_renders_run_progress_and_thumbnails():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    # 进度条/阶段提示
    assert "progress" in source
    # 缩略图与点击预览(图地址由后端给同源 /api/media,前端不能写死外网域名)
    assert "renderImages" in source
    assert "lightbox" in source
    assert "image.url" in source
    assert "oss-cn-hangzhou" not in source
    assert 'id="lightbox"' in html


def test_frontend_has_theme_toggle_that_persists():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "data-theme" in source
    assert "localStorage" in source
    assert 'id="theme"' in html


def test_hidden_overlays_stay_hidden():
    """`hidden` 属性会被 CSS 的 display 覆盖:带 display 的遮罩必须显式写 [hidden]。"""
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert 'id="lightbox"' in html and "hidden" in html
    # 遮罩用 flex 居中,所以必须有 [hidden] 覆盖,否则一打开页面就铺满全屏
    assert ".lightbox[hidden]" in css


def test_stylesheet_defines_dark_theme_variables():
    """暗夜模式靠覆盖 CSS 变量实现,不能有写死的浅色背景漏出来。"""
    css = (STATIC_DIR / "app.css").read_text(encoding="utf-8")
    assert ':root[data-theme="dark"]' in css
    assert "prefers-color-scheme" not in css or "data-theme" in css
    # 页面里凡是背景色都应来自变量,便于暗色覆盖
    assert "background: #f6f8fa" not in css
    assert "background: #eaeef2" not in css


# ---- AI 文生图:服务商配置 / 生成 / 图库管理 ----


def _solid_png(size: tuple[int, int] = (1248, 832)) -> bytes:
    """agnes 1K 档的平台原生输出;生成器会放大成交付尺寸 1536x1024。"""
    from io import BytesIO

    from PIL import Image

    buffer = BytesIO()
    Image.new("RGB", size, (200, 30, 30)).save(buffer, "PNG")
    return buffer.getvalue()


def _b64_response(png: bytes) -> httpx.Response:
    import base64

    return httpx.Response(
        200, json={"data": [{"b64_json": base64.b64encode(png).decode(), "url": None}]}
    )


def _save_provider(settings: SettingsStore, key: str = "secret-key-12345") -> None:
    settings.save(
        replace(
            settings.load(),
            image_providers=(
                ImageProvider(
                    name="agnes-25",
                    base_url="https://api.agnes-ai.cn/v1",
                    model="agnes-image-2.5-flash",
                    api_key=key,
                ),
            ),
        )
    )


def _stub_generate(monkeypatch, png: bytes) -> None:
    monkeypatch.setattr(
        image_gen.httpx, "post", lambda url, headers, json, timeout: _b64_response(png)
    )


def test_providers_route_masks_api_key(web):
    _save_provider(web.settings)
    text = httpx.get(f"{web.base}/api/providers").text
    assert "secret-key-12345" not in text  # 绝不外泄原文
    provider = httpx.get(f"{web.base}/api/providers").json()["providers"][0]
    assert provider["apiKey"] == "sec***2345"
    assert provider["hasKey"] is True
    assert provider["model"] == "agnes-image-2.5-flash"


def test_providers_put_saves_new_key(web):
    response = httpx.put(
        f"{web.base}/api/providers",
        json={
            "providers": [
                {
                    "name": "openai",
                    "baseUrl": "https://api.openai.com/v1",
                    "model": "gpt-image-1",
                    "apiKey": "sk-new-key",
                    "enabled": True,
                }
            ]
        },
    )
    assert response.status_code == 200
    assert web.settings.load().provider_for("openai").api_key == "sk-new-key"
    # 回显仍是脱敏值
    assert response.json()["providers"][0]["apiKey"] == "sk-new-key"[:3] + "***" + "sk-new-key"[-4:]


def test_providers_put_masked_value_keeps_old_key(web):
    """页面回显的脱敏值原样提交回来 = 「没改」,不能拿它覆盖真 key。"""
    _save_provider(web.settings)
    masked = httpx.get(f"{web.base}/api/providers").json()["providers"][0]["apiKey"]
    response = httpx.put(
        f"{web.base}/api/providers",
        json={
            "providers": [
                {
                    "name": "agnes-25",
                    "baseUrl": "https://api.agnes-ai.cn/v1",
                    "model": "agnes-image-2.5-flash",
                    "apiKey": masked,
                    "enabled": True,
                }
            ]
        },
    )
    assert response.status_code == 200
    assert web.settings.load().provider_for("agnes-25").api_key == "secret-key-12345"


def test_providers_put_validates(web):
    response = httpx.put(
        f"{web.base}/api/providers", json={"providers": [{"name": "x", "apiKey": ""}]}
    )
    assert response.status_code == 400
    assert "apiKey" in response.json()["error"]


def test_config_put_without_providers_preserves_them(web):
    """旧前端只保存标题/品类时不带 imageProviders:绝不顺手把 key 抹掉。"""
    _save_provider(web.settings)
    response = httpx.put(
        f"{web.base}/api/config",
        json={"title": {"prefix": "p", "suffix": "", "blockedWords": []}, "categories": []},
    )
    assert response.status_code == 200
    assert web.settings.load().provider_for("agnes-25").api_key == "secret-key-12345"


def test_generate_saves_file_then_list_serve_delete(web, monkeypatch):
    _save_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png())

    client = httpx.Client()
    record = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "snowman family"},
    ).json()
    assert record["status"] == "ok"
    assert record["file"].startswith("20") and record["file"].endswith(".png")
    import re

    assert re.fullmatch(r"\d{12}\.png", record["file"])  # yyyymmdd + 4 位序号
    assert record["bytes"] > 0
    saved = list(web.gen_dir.glob("*/*.png"))
    assert len(saved) == 1
    # manifest 同步落盘
    manifest = saved[0].parent / "manifest.json"
    assert record["file"] in manifest.read_text("utf-8")

    files = client.get(f"{web.base}/api/gen-files").json()["files"]
    assert [f["name"] for f in files] == [record["file"]]
    assert files[0]["width"] == 1536 and files[0]["height"] == 1024

    served = client.get(f"{web.base}{record['url']}")
    assert served.status_code == 200
    assert "image/png" in served.headers["content-type"]
    assert served.content == saved[0].read_bytes()

    deleted = client.delete(f"{web.base}{record['url']}")
    assert deleted.status_code == 200
    assert not saved[0].exists()
    assert client.get(f"{web.base}{record['url']}").status_code == 404


def test_generate_api_error_is_502_and_logged(web, monkeypatch):
    _save_provider(web.settings)
    monkeypatch.setattr(
        image_gen.httpx,
        "post",
        lambda url, headers, json, timeout: httpx.Response(
            400, json={"error": {"message": "内容审核拒绝"}}
        ),
    )
    client = httpx.Client()
    response = client.post(
        f"{web.base}/api/generate", json={"provider": "agnes-25", "prompt": "x"}
    )
    assert response.status_code == 502
    assert "内容审核拒绝" in response.json()["error"]


def test_generate_rejects_failing_qc_into_quarantine(web, monkeypatch):
    _save_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png((1024, 1024)))  # 尺寸不对,必被质检拦
    client = httpx.Client()
    response = client.post(
        f"{web.base}/api/generate", json={"provider": "agnes-25", "prompt": "x"}
    )
    assert response.status_code == 400
    assert "质检不过" in response.json()["error"]
    quarantine = list(web.gen_dir.glob("*/quarantine/*.png"))
    assert len(quarantine) == 1  # 废片留底,方便事后看


def test_generate_requires_prompt_and_provider(web):
    assert httpx.post(f"{web.base}/api/generate", json={}).status_code == 400
    _save_provider(web.settings)
    assert (
        httpx.post(f"{web.base}/api/generate", json={"provider": "agnes-25", "prompt": ""}).status_code
        == 400
    )
    assert (
        httpx.post(f"{web.base}/api/generate", json={"provider": "ghost", "prompt": "x"}).status_code
        == 400
    )


def test_gen_file_rejects_bad_paths(web):
    day_dir = web.gen_dir / "20261123"
    day_dir.mkdir(parents=True)
    (day_dir / "001_ok.png").write_bytes(_solid_png())
    assert httpx.get(f"{web.base}/api/gen-files/20261123/x.png").status_code == 400
    assert httpx.get(f"{web.base}/api/gen-files/nope/001_ok.png").status_code == 404
    assert httpx.get(f"{web.base}/api/gen-files/20261123/001_ok.png").status_code == 200
    assert httpx.get(f"{web.base}/api/gen-files/20261123/..%2f..%2fs.db").status_code in (400, 404)


def test_gen_file_delete_missing_is_404(web):
    response = httpx.delete(f"{web.base}/api/gen-files/20261123/001_none.png")
    assert response.status_code == 404


def test_frontend_has_gen_gallery_and_provider_config():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/generate" in source
    assert "/api/gen-files" in source
    assert "/api/providers" in source
    assert "sendToRun" in source  # 图库 → 上架选择区
    assert "loadProviders" in source
    assert 'id="tab-gen"' in html
    assert 'id="tab-files"' in html
    assert "cfg-providers" in html


# ---- 批量生成 ----


def test_generate_count_creates_multiple_files(web, monkeypatch):
    _save_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png())
    monkeypatch.setattr("temu_pod.web.server.time.sleep", lambda _s: None)  # 批量间隔不占测试时间

    client = httpx.Client()
    body = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "snowman family", "count": 3},
    ).json()
    records = body["records"]
    assert len(records) == 3
    assert all(record["status"] == "ok" for record in records)
    # 三张文件名互不冲突
    assert len({record["file"] for record in records}) == 3
    saved = list(web.gen_dir.glob("*/*.png"))
    assert len(saved) == 3


def test_generate_batch_continues_after_single_failure(web, monkeypatch):
    _save_provider(web.settings)
    monkeypatch.setattr("temu_pod.web.server.time.sleep", lambda _s: None)
    calls = {"n": 0}

    def flaky(url, headers, json, timeout):
        calls["n"] += 1
        if calls["n"] == 2:
            return httpx.Response(400, json={"error": {"message": "内容审核拒绝"}})
        return _b64_response(_solid_png())

    monkeypatch.setattr(image_gen.httpx, "post", flaky)
    client = httpx.Client()
    records = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "snowman", "count": 3},
    ).json()["records"]
    assert [record["status"] for record in records] == ["ok", "failed", "ok"]
    assert "内容审核拒绝" in records[1]["error"]
    assert len(list(web.gen_dir.glob("*/*.png"))) == 2


def test_generate_size_param(web, monkeypatch):
    _save_provider(web.settings)
    # 2K:平台原生输出就是交付尺寸,不过放大
    big = _solid_png((2496, 1664))
    monkeypatch.setattr(
        image_gen.httpx, "post", lambda url, headers, json, timeout: _b64_response(big)
    )
    client = httpx.Client()
    record = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "big one", "size": "2496x1664"},
    ).json()
    assert record["status"] == "ok"
    assert record["size"] == "2496x1664"

    # 默认(不传 size)= 1536x1024
    small = _solid_png()  # 1248x832 → 放大到 1536x1024
    monkeypatch.setattr(
        image_gen.httpx, "post", lambda url, headers, json, timeout: _b64_response(small)
    )
    default = client.post(
        f"{web.base}/api/generate", json={"provider": "agnes-25", "prompt": "small one"}
    ).json()
    assert default["size"] == "1536x1024"

    # 非法尺寸 → 400
    assert (
        client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "x", "size": "800x600"},
        ).status_code
        == 400
    )


def test_generate_openai_rejects_2k(web):
    web.settings.save(
        replace(
            web.settings.load(),
            image_providers=(ImageProvider(name="openai", api_key="k"),),
        )
    )
    response = httpx.Client().post(
        f"{web.base}/api/generate",
        json={"provider": "openai", "prompt": "x", "size": "2496x1664"},
    )
    assert response.status_code == 400
    assert "2K" in response.json()["error"]


def test_generate_rejects_bad_count(web):
    """count 只挡非正数;上限已按需求取消,不会在这里拦。"""
    _save_provider(web.settings)
    client = httpx.Client()
    for count in (0, -3, "x"):
        response = client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "x", "count": count},
        )
        assert response.status_code == 400, count
    # 上限取消:11 张能过参数校验(不起服务、不打外网, provider 找不到即停)
    not_found = client.post(
        f"{web.base}/api/generate", json={"provider": "ghost", "prompt": "x", "count": 11}
    )
    assert not_found.status_code == 400
    assert "找不到" in not_found.json()["error"]


# ---- 平台登录 ----


def test_login_roundtrip_and_never_leaks_token(web):
    payload = {
        "accessToken": "access-secret-aaa",
        "refreshToken": "refresh-secret-bbb",
        "accessTokenExpiresAt": "2026-11-23T10:00:00+00:00",
        "refreshTokenExpiresAt": "2026-12-23T10:00:00+00:00",
    }
    response = httpx.post(f"{web.base}/api/login", json={"tokenJson": json.dumps(payload)})
    assert response.status_code == 200
    assert "access-secret-aaa" not in response.text
    assert "refresh-secret-bbb" not in response.text

    tokens = web.token_store.load_tokens("default")
    assert tokens.access_token == "access-secret-aaa"
    assert tokens.refresh_token == "refresh-secret-bbb"
    assert tokens.access_expires_at is not None

    status = httpx.get(f"{web.base}/api/login").json()
    assert status["loggedIn"] is True
    assert status["accessExpiresAt"].startswith("2026-11-23T10:00:00")
    assert "access-secret" not in httpx.get(f"{web.base}/api/login").text


def test_login_not_logged_in(web):
    assert httpx.get(f"{web.base}/api/login").json() == {"loggedIn": False}


def test_login_rejects_bad_json(web):
    assert httpx.post(f"{web.base}/api/login", json={"tokenJson": "not-json"}).status_code == 400
    assert httpx.post(f"{web.base}/api/login", json={"tokenJson": {"foo": 1}}).status_code == 400
    assert web.token_store.load_tokens("default") is None


def test_frontend_has_login_and_count_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/login" in source
    assert "loadLogin" in source
    assert "saveLogin" in source
    assert 'id="login-json"' in html
    assert 'id="login-save"' in html
    assert 'id="gen-count"' in html


# ---- 常用提示词 ----


def test_gen_prompts_roundtrip(web):
    prompts = ["snowman family, watercolor", "reindeer with lights"]
    response = httpx.put(f"{web.base}/api/gen-prompts", json={"prompts": prompts})
    assert response.status_code == 200
    assert httpx.get(f"{web.base}/api/gen-prompts").json()["prompts"] == prompts
    # 落盘:重启后仍在
    assert SettingsStore(web.tmp / "s.db").load().gen_prompts == tuple(prompts)


def test_gen_prompts_validation(web):
    # 空串/纯空白在解析时被静默丢弃,不算错误
    dropped = httpx.put(f"{web.base}/api/gen-prompts", json={"prompts": ["ok", "  "]})
    assert dropped.status_code == 200
    assert dropped.json()["prompts"] == ["ok"]

    for bad in (["dup", "dup"], ["x" * 501], "not-a-list"):
        response = httpx.put(f"{web.base}/api/gen-prompts", json={"prompts": bad})
        assert response.status_code == 400, bad


def test_gen_prompts_survive_config_put(web):
    httpx.put(f"{web.base}/api/gen-prompts", json={"prompts": ["keep me"]})
    response = httpx.put(
        f"{web.base}/api/config",
        json={"title": {"prefix": "p", "suffix": "", "blockedWords": []}, "categories": []},
    )
    assert response.status_code == 200
    assert httpx.get(f"{web.base}/api/gen-prompts").json()["prompts"] == ["keep me"]


# ---- 批量生成:数量不限上限 + 自定义间隔 ----


def test_generate_count_has_no_upper_cap(web, monkeypatch):
    _save_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png())
    slept: list[float] = []
    monkeypatch.setattr("temu_pod.web.server.time.sleep", slept.append)

    client = httpx.Client()
    body = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "xmas tree", "count": 12, "interval": 0.5},
    ).json()
    assert len(body["records"]) == 12
    assert all(record["status"] == "ok" for record in body["records"])
    assert len(list(web.gen_dir.glob("*/*.png"))) == 12
    # 11 次间隔,用的就是传入的 0.5 秒
    assert slept == [0.5] * 11


def test_generate_interval_validation(web):
    _save_provider(web.settings)
    client = httpx.Client()
    for interval in (-1, 601, "fast"):
        response = client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "x", "count": 2, "interval": interval},
        )
        assert response.status_code == 400, interval


def test_frontend_has_prompt_and_interval_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/gen-prompts" in source
    assert "loadGenPrompts" in source
    assert "saveCurrentPrompt" in source
    assert 'id="gen-interval"' in html
    assert 'id="gen-prompt-pick"' in html
    assert 'id="gen-prompts-list"' in html
    assert 'id="gen-prompt-save"' in html


# ---- 参考图(图生图) ----


def test_ref_image_upload_list_generate_delete(web, monkeypatch):
    _save_provider(web.settings)
    # 上传参考图(1248x832,即 agnes 1K 原生输出尺寸)
    ref_png = _solid_png()
    client = httpx.Client()
    ref_name = client.post(
        f"{web.base}/api/ref-images",
        params={"filename": "参考底图.png"},
        content=ref_png,
    ).json()["name"]
    assert ref_name.endswith("参考底图.png")

    refs = client.get(f"{web.base}/api/ref-images").json()["refs"]
    assert [r["name"] for r in refs] == [ref_name]
    assert refs[0]["width"] == 1248 and refs[0]["height"] == 832
    served = client.get(f"{web.base}{refs[0]['url']}")
    assert served.status_code == 200 and served.content == ref_png

    # 带参考图生成:agnes 收到的是 Data URI,且出图落盘
    seen: dict = {}
    from PIL import Image as _PILImage

    variant_png = _solid_png()

    def fake_post(url, headers, json, timeout):
        seen.update(json=json)
        return _b64_response(variant_png)

    monkeypatch.setattr(image_gen.httpx, "post", fake_post)
    record = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "keep composition, recolor blue", "refImage": ref_name},
    ).json()
    assert record["status"] == "ok"
    assert record["refImage"] is True
    image_uri = seen["json"]["extra_body"]["image"][0]
    assert image_uri.startswith("data:image/png;base64,")
    import base64

    assert base64.b64decode(image_uri.split(",", 1)[1]) == ref_png

    deleted = client.delete(f"{web.base}{refs[0]['url']}")
    assert deleted.status_code == 200
    assert client.get(f"{web.base}/api/ref-images").json()["refs"] == []


def test_ref_image_rejects_bad_upload_and_paths(web):
    client = httpx.Client()
    bad = client.post(
        f"{web.base}/api/ref-images", params={"filename": "a.gif"}, content=b"x"
    )
    assert bad.status_code == 400
    assert client.get(f"{web.base}/api/ref-images/nope.png").status_code == 400
    assert client.get(f"{web.base}/api/ref-images/12345678-..%2fs.db").status_code in (400, 404)
    assert client.delete(f"{web.base}/api/ref-images/00000000-none.png").status_code == 404


def test_generate_unknown_ref_is_400(web, monkeypatch):
    _save_provider(web.settings)
    client = httpx.Client()
    response = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "x", "refImage": "00000000-ghost.png"},
    )
    assert response.status_code == 404


def test_frontend_has_ref_image_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/ref-images" in source
    assert "uploadRefImage" in source
    assert "refImage" in source
    assert 'id="ref-file"' in html
    assert 'id="ref-list"' in html
    assert 'id="gen-tier"' in html
    assert 'id="gen-ratio"' in html


# ---- 差异化注入(vary / fullBleed) ----


def test_generate_vary_makes_distinct_prompts(web, monkeypatch):
    """批量 + vary:每张发给模型的 prompt 都不同,manifest 留的就是最终版。"""
    _save_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png())
    monkeypatch.setattr("temu_pod.web.server.time.sleep", lambda _s: None)

    seen_prompts: list[str] = []

    def spy_post(url, headers, json, timeout):
        seen_prompts.append(json["prompt"])
        return _b64_response(_solid_png())

    monkeypatch.setattr(image_gen.httpx, "post", spy_post)
    client = httpx.Client()
    records = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "christmas gnomes", "count": 4, "vary": True},
    ).json()["records"]
    assert all(record["status"] == "ok" for record in records)
    assert len(set(seen_prompts)) == 4  # 四张各拿了一套风格变体
    assert all(p.startswith("christmas gnomes, ") for p in seen_prompts)
    # 回给页面/manifest 的 prompt 就是实际发送版,可复现
    assert [r["prompt"] for r in records] == seen_prompts


def test_generate_full_bleed_appended(web, monkeypatch):
    _save_provider(web.settings)
    seen: dict = {}

    def spy_post(url, headers, json, timeout):
        seen["prompt"] = json["prompt"]
        return _b64_response(_solid_png())

    monkeypatch.setattr(image_gen.httpx, "post", spy_post)
    client = httpx.Client()
    record = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "buffalo plaid", "fullBleed": True},
    ).json()
    assert record["status"] == "ok"
    assert "edge to edge" in seen["prompt"]


def test_frontend_has_vary_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "gen-style-chips" in html
    assert "gen-fullbleed" in html
    assert "gen-mode" in html
    assert "GEN_EXAMPLES" in source
    assert "renderGenStyleChips" in source
    assert "style: state.genStyle" in source


# ---- 流水线路由 ----


def _pipeline_provider(settings: SettingsStore) -> None:
    settings.save(
        replace(
            settings.load(),
            image_providers=(
                ImageProvider(
                    name="agnes-25",
                    base_url="https://api.agnes-ai.cn/v1",
                    model="agnes-image-2.5-flash",
                    api_key="k",
                    chat_model="agnes-2.0-flash",
                ),
            ),
        )
    )


def _chat_stub(monkeypatch, themes=None, subjects=None):
    """按 prompt 内容返回主题或主体 JSON,模拟文本模型。"""

    def fake_chat(provider, messages, images=None, timeout=60.0):
        content = messages[0]["content"]
        if "差异化主题" in content:
            payload = themes if themes is not None else [{"name": "雪地精灵", "prompt": "snow gnomes"}]
        else:
            payload = subjects if subjects is not None else [{"name": "地精", "prompt": "cute gnome"}]
        return image_gen.ChatResult(True, json.dumps(payload))

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)


def test_pipeline_full_flow_to_mass(web, monkeypatch):
    _pipeline_provider(web.settings)
    _chat_stub(monkeypatch, themes=[{"name": "雪地精灵", "prompt": "snow gnomes"}])
    monkeypatch.setattr(
        image_gen.httpx, "post", lambda url, headers, json, timeout: _b64_response(_solid_png())
    )
    monkeypatch.setattr("temu_pod.gen_pipeline.time.sleep", lambda _s: None)

    client = httpx.Client()
    # Stage 1:建 run + brainstorm 主题
    run = client.post(
        f"{web.base}/api/pipeline/runs", json={"seed": "圣诞节,地垫"}
    ).json()
    assert run["stage"] == "themes"
    assert run["proposedThemes"][0]["name"] == "雪地精灵"

    # 确认主题 -> 进主题库
    run = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/themes",
        json={"themes": run["proposedThemes"]},
    ).json()
    assert run["stage"] == "subjects"
    assert web.settings.load().gen_themes[0].name == "雪地精灵"

    # Stage 2:展开主体(违禁词:配置一个试试剔除)
    web.settings.save(
        replace(web.settings.load(), title=web.settings.load().title.__class__(prefix="【JIT】", suffix="", blocked_words=("禁用词",)))
    )
    result = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/subjects/brainstorm",
        json={"themeId": run["themes"][0]["id"]},
    ).json()
    assert result["subjects"][0]["name"] == "地精"

    run = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/subjects",
        json={"subjects": [{**result["subjects"][0], "themeId": run["themes"][0]["id"], "master": False}]},
    ).json()
    assert run["stage"] == "mass"
    assert len(run["styleSlots"]) == 6
    # 槽位带中文标签
    assert all(slot.get("label") for slot in run["styleSlots"])
    assert "画风" in run["styleSlots"][0]["label"]

    # Stage 3:量产(后台线程),轮询到 done
    started = client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/mass").json()
    assert started["started"] is True
    assert client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/mass").json()["started"] is False  # 重复启动被拒

    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        state = client.get(f"{web.base}/api/pipeline/runs/{run['runId']}").json()
        if not state.get("massRunning"):
            break
        time.sleep(0.05)
    assert state.get("stage") == "done", state
    assert state["massSummary"] == {"ok": 6, "total": 6}
    assert all(s["status"] == "ok" for s in state["subjects"][0]["slots"].values())

    # 图库带流水线标签
    files = client.get(f"{web.base}/api/gen-files").json()["files"]
    tagged = [f for f in files if f.get("pipeline") == run["runId"]]
    assert len(tagged) == 6
    assert all(f["theme"] == "雪地精灵" and f["subject"] == "地精" for f in tagged)
    assert {f["slot"] for f in tagged} == {1, 2, 3, 4, 5, 6}


def test_pipeline_auto_mode_and_chat_failure(web, monkeypatch):
    _pipeline_provider(web.settings)
    # chat 失败:auto 模式也不硬失败,run 落到空主题
    monkeypatch.setattr(
        image_gen, "chat_completion", lambda *a, **k: image_gen.ChatResult(False, error="网络错误")
    )
    client = httpx.Client()
    run = client.post(f"{web.base}/api/pipeline/runs", json={"seed": "x", "auto": True}).json()
    assert run["stage"] == "subjects"  # auto 直接确认(空列表也走)
    assert run["themes"] == []


def test_pipeline_requires_seed_and_valid_stages(web):
    _pipeline_provider(web.settings)
    client = httpx.Client()
    # 空 body = 默认按翼模式,合法
    ok = client.post(f"{web.base}/api/pipeline/runs", json={})
    assert ok.status_code == 200 and ok.json()["mode"] == "buckets"
    # 自由模式缺 seed/ref 才 400
    assert (
        client.post(f"{web.base}/api/pipeline/runs", json={"mode": "free"}).status_code == 400
    )
    assert client.get(f"{web.base}/api/pipeline/runs/ghost-1").status_code == 404


def test_frontend_has_pipeline_and_gallery_grouping():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/pipeline/runs" in source
    assert "plStart" in source and "plStartMass" in source
    assert "startPipelinePoll" in source
    assert "toggleFilesGroup" in source
    assert 'id="tab-pipeline"' in html
    assert 'id="pl-seed"' in html
    assert 'id="pl-subjects"' in html
    assert 'id="pl-mass-start"' in html
    assert 'id="files-group"' in html
    assert 'id="pl-seed-pick"' in html
    assert 'id="pl-theme-custom"' in html
    assert "pick-card" in source
    assert "defaultThemeCards" in source


def test_frontend_js_parses():
    """前端是整个页面的开关:一处语法错误 = 全站标签点不动。用 node 做语法检查。"""
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        pytest.skip("本机没有 node,跳过语法检查")
    result = subprocess.run(
        [node, "--check", str(STATIC_DIR / "app.js")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


# ---- 风格槽编辑 / 取消量产 / 示例图 ----


def test_pipeline_slots_save_validates(web, monkeypatch):
    _pipeline_provider(web.settings)
    _chat_stub(monkeypatch)
    client = httpx.Client()
    run = _pipeline_run_to_mass(web, client, monkeypatch)

    good = [
        {"style": image_gen.STYLE_MODIFIERS[0], "composition": image_gen.COMPOSITION_MODIFIERS[0], "color": image_gen.COLOR_MODIFIERS[0]}
    ]
    run = client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/slots", json={"slots": good}).json()
    assert len(run["styleSlots"]) == 1
    assert run["styleSlots"][0]["label"]

    bad = [{"style": "不存在的画风", "composition": "x", "color": "y"}]
    assert client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/slots", json={"slots": bad}).status_code == 400


def _pipeline_run_to_mass(web, client, monkeypatch):
    """helper:建 run 一路确认到 mass 阶段(stub chat)。"""
    run = client.post(f"{web.base}/api/pipeline/runs", json={"seed": "x"}).json()
    run = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/themes",
        json={"themes": run["proposedThemes"][:1]},
    ).json()
    result = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/subjects/brainstorm",
        json={"themeId": run["themes"][0]["id"]},
    ).json()
    return client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/subjects",
        json={"subjects": [{**result["subjects"][0], "themeId": run["themes"][0]["id"], "master": False}]},
    ).json()


def test_pipeline_stop_endpoint(web, monkeypatch):
    _pipeline_provider(web.settings)
    _chat_stub(monkeypatch)
    _stub_generate(monkeypatch, _solid_png())
    monkeypatch.setattr("temu_pod.gen_pipeline.time.sleep", lambda _s: None)
    client = httpx.Client()
    run = _pipeline_run_to_mass(web, client, monkeypatch)

    assert client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/stop").status_code == 409  # 没在跑
    assert client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/mass").json()["started"] is True
    assert client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/stop").json()["stopping"] is True
    # 再点一次:线程还没收干净时是幂等 200,已收干净是 409,都合法
    assert client.post(f"{web.base}/api/pipeline/runs/{run['runId']}/stop").status_code in (200, 409)

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        state = client.get(f"{web.base}/api/pipeline/runs/{run['runId']}").json()
        if not state.get("massRunning"):
            break
        time.sleep(0.05)
    assert state["massError"] == "已手动停止"
    assert state["stage"] == "mass"  # 可续跑


def test_style_examples_endpoint(web, monkeypatch):
    _pipeline_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png())
    monkeypatch.setattr("temu_pod.gen_pipeline.time.sleep", lambda _s: None)
    client = httpx.Client()
    body = client.get(f"{web.base}/api/pipeline/style-examples").json()
    assert len(body["examples"]) == len(image_gen.STYLE_MODIFIERS)
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        body = client.get(f"{web.base}/api/pipeline/style-examples").json()
        if body["allReady"]:
            break
        time.sleep(0.1)
    assert body["allReady"]
    first = body["examples"][0]
    served = client.get(f"{web.base}{first['url']}")
    assert served.status_code == 200 and "image/png" in served.headers["content-type"]
    assert client.get(f"{web.base}/api/pipeline/style-examples/evil.png").status_code == 400


def test_frontend_has_slot_cards_and_stop():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "slot-card" in source
    assert "plStopMass" in source
    assert "loadStyleExamples" in source
    assert 'id="pl-mass-stop"' in html
    assert 'id="pl-slots-save"' in html
    assert 'id="pl-slot-gallery"' in html
    assert 'id="pl-slot-style"' in html


def test_pipeline_run_with_reference_image(web, monkeypatch):
    _pipeline_provider(web.settings)
    seen: dict = {}

    def fake_chat(provider, messages, images=None, timeout=60.0):
        seen["images"] = images
        return image_gen.ChatResult(True, '[{"name": "看图主题", "prompt": "p", "promptCn": "c"}]')

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    png = _solid_png()
    ref_name = httpx.Client().post(
        f"{web.base}/api/ref-images", params={"filename": "ref.png"}, content=png
    ).json()["name"]

    run = httpx.Client().post(
        f"{web.base}/api/pipeline/runs", json={"seed": "", "refImage": ref_name}
    ).json()
    assert run["refImage"] is True
    assert run["proposedThemes"][0]["name"] == "看图主题"
    assert seen["images"] and seen["images"][0].startswith("data:image/png;base64,")

    # 自由模式下 seed 和参考图都没有 → 400
    assert (
        httpx.Client().post(f"{web.base}/api/pipeline/runs", json={"mode": "free"}).status_code
        == 400
    )


def test_generate_always_sends_flat_2d_suffix(web, monkeypatch):
    """硬约束:不管单发走哪条路径,发给模型的 prompt 都必须带 2D 平面后缀。"""
    _save_provider(web.settings)
    seen: dict = {}

    def spy(url, headers, json, timeout):
        seen["prompt"] = json["prompt"]
        return _b64_response(_solid_png())

    monkeypatch.setattr(image_gen.httpx, "post", spy)
    client = httpx.Client()
    # 不带 vary 的最朴素路径
    client.post(f"{web.base}/api/generate", json={"provider": "agnes-25", "prompt": "plain tree"})
    assert image_gen.FLAT_2D_MODIFIER in seen["prompt"]
    assert seen["prompt"].startswith("plain tree")
    # vary 路径
    client.post(f"{web.base}/api/generate", json={"provider": "agnes-25", "prompt": "vary tree", "count": 1, "vary": True})
    assert image_gen.FLAT_2D_MODIFIER in seen["prompt"]


def test_generate_with_ratio_and_style(web, monkeypatch):
    """image-2 式参数:tier+ratio 走文档尺寸表,style 固定画风。"""
    _save_provider(web.settings)
    seen: dict = {}
    calls = {"n": 0}

    def spy(url, headers, json, timeout):
        seen.update(json=json)
        calls["n"] += 1
        # 按请求的档位回对应原生尺寸的假图,QC 才能过
        size = (1312, 736) if json.get("ratio") == "16:9" else ((2496, 1664) if json.get("size") == "2K" else (1248, 832))
        return _b64_response(_solid_png(size))

    monkeypatch.setattr(image_gen.httpx, "post", spy)
    client = httpx.Client()
    record = client.post(
        f"{web.base}/api/generate",
        json={
            "provider": "agnes-25",
            "prompt": "banner scene",
            "tier": "1K",
            "ratio": "16:9",
            "style": image_gen.STYLE_MODIFIERS[0],
        },
    ).json()
    assert record["status"] == "ok"
    assert seen["json"]["ratio"] == "16:9"
    assert image_gen.STYLE_MODIFIERS[0] in seen["json"]["prompt"]  # 固定画风进了 prompt

    # 老 size 参数兼容
    assert (
        client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "legacy", "size": "2496x1664"},
        ).status_code
        == 200
    )
    # 非法比例
    assert (
        client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "x", "ratio": "5:4"},
        ).status_code
        == 400
    )


# ---- 内容翼路由与按翼流水线 ----


def test_gen_buckets_roundtrip(web):
    buckets = httpx.get(f"{web.base}/api/gen-buckets").json()["buckets"]
    assert len(buckets) == 10  # 默认 10 翼
    assert buckets[0]["code"] == "christmas"

    buckets[0]["weight"] = 35
    buckets[9]["enabled"] = False
    saved = httpx.put(f"{web.base}/api/gen-buckets", json={"buckets": buckets}).json()["buckets"]
    assert saved[0]["weight"] == 35
    assert saved[9]["enabled"] is False
    # 重启后仍在
    again = httpx.get(f"{web.base}/api/gen-buckets").json()["buckets"]
    assert again[0]["weight"] == 35


def test_pipeline_buckets_mode(web, monkeypatch):
    _pipeline_provider(web.settings)
    seen_prompts: list = []

    def fake_chat(provider, messages, images=None, timeout=60.0):
        content = messages[0]["content"]
        seen_prompts.append(content)
        if "内容翼" in content:
            # 按翼 brainstorm:返回该翼的两个主题
            return image_gen.ChatResult(
                True,
                '[{"name": "翼主题一", "prompt": "bucket theme one", "promptCn": "翼主题一"},'
                ' {"name": "翼主题二", "prompt": "bucket theme two", "promptCn": "翼主题二"}]',
            )
        return image_gen.ChatResult(True, '[{"name": "主体", "prompt": "subject", "story": "doing something", "promptCn": "主体"}]')

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    client = httpx.Client()

    # 只启用 2 个翼,各 50 权重,total=4 -> 每翼 2 个主题
    buckets = httpx.get(f"{web.base}/api/gen-buckets").json()["buckets"]
    for b in buckets:
        b["enabled"] = b["code"] in ("christmas", "evergreen")
        b["weight"] = 50
    httpx.put(f"{web.base}/api/gen-buckets", json={"buckets": buckets})

    run = client.post(f"{web.base}/api/pipeline/runs", json={"mode": "buckets", "total": 4}).json()
    assert run["mode"] == "buckets"
    assert run["allocation"] == {"christmas": 2, "evergreen": 2}
    assert len(run["proposedThemes"]) == 4
    assert {t["bucket"] for t in run["proposedThemes"]} == {"christmas", "evergreen"}
    # 每个翼的 brainstorm prompt 都带了内容范围
    bucket_prompts = [p for p in seen_prompts if "内容翼" in p]
    assert len(bucket_prompts) == 2
    assert any("圣诞老人装备" in p for p in bucket_prompts)

    # 确认主题 -> 主体展开带上翼范围
    run = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/themes",
        json={"themes": run["proposedThemes"][:2]},
    ).json()
    result = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/subjects/brainstorm",
        json={"themeId": run["themes"][0]["id"]},
    ).json()
    assert result["subjects"]
    subject_prompt = [p for p in seen_prompts if "小故事场景" in p][-1]
    assert "圣诞老人装备" in subject_prompt  # props 取材范围进了主体 prompt


def test_frontend_has_bucket_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/gen-buckets" in source
    assert "loadBuckets" in source and "saveBuckets" in source
    assert "allocate" not in source  # 分配在服务端
    assert 'id="pl-buckets"' in html
    assert 'id="pl-total"' in html
    assert 'id="pl-buckets-save"' in html
    assert 'name="pl-mode"' in html


def test_frontend_bucket_add_delete_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "addBucket" in source
    assert 'id="pl-bucket-add"' in html
    assert 'data-field="code"' in source or "bucket.code" in source


# ---- 槽位词库配置 ----


def test_slot_pools_roundtrip_and_custom_style(web, monkeypatch):
    pools = httpx.get(f"{web.base}/api/gen-slot-pools").json()
    assert len(pools["styles"]) == 9  # 默认词库
    assert pools["styles"][0]["cn"] == "水彩"

    # 自定义一个词库并保存
    custom_styles = [{"en": "neon graffiti style", "cn": "霓虹涂鸦"}]
    saved = httpx.put(
        f"{web.base}/api/gen-slot-pools", json={"styles": custom_styles}
    ).json()
    assert saved["styles"] == [{"en": "neon graffiti style", "cn": "霓虹涂鸦"}]
    assert len(saved["compositions"]) == 6  # 没传的组不动

    # 生成页用自定义画风:校验通过且进 prompt
    _save_provider(web.settings)
    seen: dict = {}

    def spy(url, headers, json, timeout):
        seen["prompt"] = json["prompt"]
        return _b64_response(_solid_png())

    monkeypatch.setattr(image_gen.httpx, "post", spy)
    client = httpx.Client()
    record = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": "xmas cat", "style": "neon graffiti style"},
    ).json()
    assert record["status"] == "ok"
    assert "neon graffiti style" in seen["prompt"]

    # 旧画风已不在词库 -> 400
    assert (
        client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "x", "style": "watercolor painting style"},
        ).status_code
        == 400
    )

    # 恢复默认
    reset = httpx.put(f"{web.base}/api/gen-slot-pools", json={"reset": True}).json()
    assert len(reset["styles"]) == 9
    assert httpx.get(f"{web.base}/api/gen-slot-pools").json()["styles"][0]["cn"] == "水彩"


def test_slot_pools_validation(web):
    assert httpx.put(f"{web.base}/api/gen-slot-pools", json={"styles": []}).status_code == 400
    assert (
        httpx.put(f"{web.base}/api/gen-slot-pools", json={"styles": [{"en": "", "cn": "x"}]}).status_code
        == 400
    )
    dup = [{"en": "same", "cn": "a"}, {"en": "same", "cn": "b"}]
    assert httpx.put(f"{web.base}/api/gen-slot-pools", json={"styles": dup}).status_code == 400


def test_frontend_has_pool_editor():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/gen-slot-pools" in source
    assert "loadSlotPools" in source and "saveSlotPools" in source
    assert 'id="pool-terms"' in html
    assert 'id="pool-save"' in html
    assert 'id="pool-reset"' in html
    assert 'name="pool-kind"' in html


def test_static_files_sent_with_no_cache(web):
    """HTML/JS 迭代快,必须禁缓存,否则浏览器新旧混跑会出现按钮消失这类问题。"""
    for path in ("/", "/static/app.js", "/static/app.css"):
        response = httpx.get(f"{web.base}{path}")
        assert response.headers.get("cache-control") == "no-cache", path


def test_frontend_bucket_summary():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "renderBucketSummary" in source
    assert "当前生效" in source
    assert 'id="pl-bucket-summary"' in html


def test_frontend_subjects_accept_story_only():
    """新 schema 主体可能只有 story 没有 prompt,前端确认逻辑不能把它滤掉。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert "s.prompt || s.story" in source
    assert "subject.prompt || subject.story" in source


# ---- 字体风格库 ----


def test_fonts_pool_and_generate(web, monkeypatch):
    pools = httpx.get(f"{web.base}/api/gen-slot-pools").json()
    assert len(pools["fonts"]) == 9
    assert pools["fonts"][0]["cn"] == "粗圆体"

    # 自定义字体保存
    saved = httpx.put(
        f"{web.base}/api/gen-slot-pools",
        json={"fonts": [{"en": "pixel art lettering", "cn": "像素字"}]},
    ).json()
    assert saved["fonts"] == [{"en": "pixel art lettering", "cn": "像素字"}]

    # 生成带字体参数
    _save_provider(web.settings)
    seen: dict = {}

    def spy(url, headers, json, timeout):
        seen["prompt"] = json["prompt"]
        return _b64_response(_solid_png())

    monkeypatch.setattr(image_gen.httpx, "post", spy)
    client = httpx.Client()
    record = client.post(
        f"{web.base}/api/generate",
        json={"provider": "agnes-25", "prompt": 'the words "Hi"', "font": "pixel art lettering"},
    ).json()
    assert record["status"] == "ok"
    assert "text rendered in pixel art lettering" in seen["prompt"]

    # 不在词库里的字体 → 400
    assert (
        client.post(
            f"{web.base}/api/generate",
            json={"provider": "agnes-25", "prompt": "x", "font": "comic sans"},
        ).status_code
        == 400
    )

    # 恢复默认(连字体一起清)
    reset = httpx.put(f"{web.base}/api/gen-slot-pools", json={"reset": True}).json()
    assert len(reset["fonts"]) == 9


def test_font_examples_endpoint(web, monkeypatch):
    _pipeline_provider(web.settings)
    _stub_generate(monkeypatch, _solid_png())
    client = httpx.Client()
    body = client.get(f"{web.base}/api/pipeline/font-examples").json()
    assert len(body["examples"]) == 9
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        body = client.get(f"{web.base}/api/pipeline/font-examples").json()
        if body["allReady"]:
            break
        time.sleep(0.1)
    assert body["allReady"]
    served = client.get(f"{web.base}{body['examples'][0]['url']}")
    assert served.status_code == 200


def test_frontend_has_font_cards():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "renderFontCards" in source
    assert "loadFontExamples" in source
    assert "genFont" in source
    assert 'id="gen-font-cards"' in html
    assert 'value="fonts"' in html


# ---- 原型配比与按原型展开 ----


def test_archetypes_roundtrip(web):
    archetypes = httpx.get(f"{web.base}/api/gen-archetypes").json()["archetypes"]
    assert len(archetypes) == 4
    assert archetypes[0]["code"] == "text"

    archetypes[0]["weight"] = 50
    archetypes[1]["variants"] = 6
    saved = httpx.put(f"{web.base}/api/gen-archetypes", json={"archetypes": archetypes}).json()["archetypes"]
    assert saved[0]["weight"] == 50 and saved[1]["variants"] == 6


def test_subjects_expand_endpoint(web, monkeypatch):
    _pipeline_provider(web.settings)
    payloads = {
        "标语": '[{"phrase": "Nice Butt", "name": "标语", "promptCn": "标语"}]',
        "符号款": '[{"name": "姜饼人", "prompt": "a gingerbread man", "promptCn": "姜饼人"}]',
        "满铺纹样": '[{"name": "纹样", "motifs": ["pine"], "promptCn": "纹样"}]',
        "边框款": '[{"name": "边框", "prompt": "holly", "promptCn": "边框"}]',
    }

    def fake_chat(provider, messages, images=None, timeout=60.0):
        content = messages[0]["content"]
        if "差异化主题" in content or "内容翼" in content:
            return image_gen.ChatResult(True, '[{"name": "圣诞", "prompt": "christmas", "promptCn": "圣诞"}]')
        for marker, payload in payloads.items():
            if marker in content:
                return image_gen.ChatResult(True, payload)
        return image_gen.ChatResult(True, "[]")

    monkeypatch.setattr(image_gen, "chat_completion", fake_chat)
    client = httpx.Client()
    run = client.post(f"{web.base}/api/pipeline/runs", json={"seed": "圣诞"}).json()
    run = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/themes",
        json={"themes": run["proposedThemes"][:1]},
    ).json()
    result = client.post(
        f"{web.base}/api/pipeline/runs/{run['runId']}/subjects/expand",
        json={"themeId": run["themes"][0]["id"]},
    ).json()
    assert len(result["groups"]) == 4
    by_code = {g["archetype"]: g for g in result["groups"]}
    assert by_code["text"]["subjects"][0]["phrase"] == "Nice Butt"
    assert by_code["symbol"]["subjects"][0]["variants"] == 4  # 带变体数快照
    assert by_code["allover"]["subjects"][0]["motifs"] == ["pine"]


def test_frontend_has_archetype_controls():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "/api/gen-archetypes" in source
    assert "subjects/expand" in source
    assert "loadArchetypes" in source and "saveArchetypes" in source
    assert 'id="pl-archetypes"' in html
    assert 'id="pl-archetypes-save"' in html


def test_config_page_has_subtabs():
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    assert "showCfgTab" in source
    assert "CFG_TABS" in source
    assert 'class="subnav"' in html
    for tab in ("platform", "title", "ai", "pools"):
        assert f'data-cfgtab="{tab}"' in html
    # 每个子页签容器都存在且不重复
    assert html.count('id="login-save"') == 1


def test_el_helper_sets_input_value():
    """el() 给 input 赋值必须走 value:textContent 在 input 上不显示,
    会导致配置表看起来「默认值都为空」但数据其实在。"""
    source = (STATIC_DIR / "app.js").read_text(encoding="utf-8")
    assert 'tag === "input" || tag === "textarea"' in source
    assert "node.value = String(text)" in source
