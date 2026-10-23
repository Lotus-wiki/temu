"""单件编排测试:用可编排的 MockTransport 串起整条链路。"""

from __future__ import annotations

import json

import httpx
import pytest
from helpers import FIXTURES, _fixture, _tiny_png, make_client

from temu_pod import cli
from temu_pod.cn_client import CnError
from temu_pod.pipeline import publish_and_wait, run_one
from temu_pod.reports import ReportStore
from temu_pod.tasks import PHASE_SUCCESS, PHASE_WAIT_PUBLISH, derive_phase


def _json(name: str) -> dict:
    return _fixture(name)


_PICTURE_NOS = ["TJ261023G222TX158AGY", "TJ261023G222TX12QE4H"]


def _scripted_client(
    calls: list[str],
    *,
    bad_title: bool = False,
    publish_done: bool = False,
    on_title=None,
    fail_second_title: bool = False,
):
    """按路径分派,返回夹具里那份真实形状的响应。

    on_title:收到标题请求体时回调(用于断言前缀/违禁词确实发出去了)。
    fail_second_title:第二次及以后的标题请求返回 success=False(串行失败隔离用)。
    """
    title_data = _json("title_generate.response.json")
    if bad_title:
        for row in title_data["data"]["rows"]:
            row["success"] = False
            row["errorMessage"] = "生成失败"

    # 标题接口只会为本次上传的图返回标题,所以记录一下 confirm 过的图号
    confirmed: list[str] = []

    def _task_record(published: bool) -> dict:
        return {
            "taskId": 20562,
            "goodsId": 96,
            "storeId": 1216,
            "totalCount": 2,
            "mockupSuccessCount": 2,
            "publishSuccessCount": 2 if published else 0,
            "successCount": 2 if published else 0,
            "failedCount": 0,
            "listingStatus": "SUCCESS" if published else "WAIT_PUBLISH",
            "tabCode": "ALL",
            "content": "",
        }

    # 真实流转:发布前 WAIT_PUBLISH,publish-start 之后才 SUCCESS。
    # publish_done=True 表示"这个任务在平台侧已经上架过了"(用于防重入用例)。
    state = {"published": publish_done}
    title_calls = {"n": 0}

    storage = _json("gallery_storage.response.json")
    shelf_init = _json("shelf_init.response.json")
    preset_detail = _json("preset_detail.response.json")
    goods_detail = _json("goods_detail.response.json")

    def handler(request: httpx.Request) -> httpx.Response:
        url = request.url
        path = url.path
        calls.append(f"{request.method} {path}")

        if path.endswith("/merchant/gallery/storage"):
            return httpx.Response(200, json=storage)
        if path.endswith("/merchant/gallery/uploads/confirm"):
            body = json.loads(request.content)
            ids = body["galleryImageIds"]
            confirmed[:] = _PICTURE_NOS[: len(ids)]
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "successCount": len(ids),
                        "failedCount": 0,
                        "items": [
                            {
                                "galleryImageId": gid,
                                "success": True,
                                "pictureNo": no,
                                "originalFileName": "p.png",
                            }
                            for gid, no in zip(ids, confirmed)
                        ],
                    },
                },
            )
        if path.endswith("/merchant/gallery/uploads"):
            body = json.loads(request.content)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {
                        "allowed": True,
                        "availableBytes": 10**9,
                        "items": [
                            {
                                "galleryImageId": 2403301 + index,
                                "clientItemNo": item["clientItemNo"],
                                "objectKey": "k/pattern.png",
                                "uploadUrl": f"https://oss.example/{item['clientItemNo']}",
                                "headers": {},
                            }
                            for index, item in enumerate(body["items"])
                        ],
                    },
                },
            )
        if url.host == "oss.example":
            return httpx.Response(200)
        if path.endswith("/merchant/selection/shelf/title/generate"):
            body = json.loads(request.content)
            title_calls["n"] += 1
            if on_title is not None:
                on_title(body)
            # 真实接口只为本次这些图案返回标题,所以按本次图号裁剪夹具
            rows = [row for row in title_data["data"]["rows"] if row["pictureNo"] in set(confirmed)]
            rows = rows or title_data["data"]["rows"][:1]
            if fail_second_title and title_calls["n"] >= 2:
                rows = [
                    {**row, "success": False, "errorMessage": "生成失败"} for row in rows
                ]
            return httpx.Response(200, json={"code": 0, "data": {"rows": rows}})
        if path.endswith("/merchant/selection/shelf/init"):
            return httpx.Response(200, json=shelf_init)
        if path.endswith("/merchant/selection/shelf/preset/detail"):
            return httpx.Response(200, json=preset_detail)
        if path.endswith("/goods/96/detail"):
            return httpx.Response(200, json=goods_detail)
        if path.endswith("/merchant/selection/shelf/task/submit"):
            return httpx.Response(200, json=_json("submit.response.json"))
        if path.endswith("/merchant/task/publish-start"):
            calls.append("publish-start")
            state["published"] = True
            return httpx.Response(200, json={"code": 0, "data": None})
        if path.endswith("/merchant/task/publish-items"):
            return httpx.Response(200, json=_json("publish_items.response.json"))
        if path.endswith("/merchant/task/page"):
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"tabs": [], "page": {"records": [_task_record(state["published"])]}},
                },
            )
        raise AssertionError(f"未编排的请求: {request.method} {url}")

    return make_client(handler)


def test_run_one_stops_before_publish(tmp_path):
    calls: list[str] = []
    client = _scripted_client(calls)
    reports = ReportStore(tmp_path / "r.db")

    result = run_one(
        client,
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="1PC 化妆包",
    )

    assert result.publish_ready is True
    assert result.task_id == 20562
    assert not any("publish-start" in c for c in calls)  # 关键断言:没有自动发布


def test_run_one_records_job_progress(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    result = run_one(
        _scripted_client([]),
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="x",
    )
    job = reports.get_job(result.job_id)
    assert job["picture_no"].startswith("TJ")
    assert job["submit_batch_no"].startswith("SSB")
    assert job["task_id"] == 20562
    assert job["phase"] == PHASE_WAIT_PUBLISH
    assert [e["step"] for e in reports.list_events(result.job_id)] == [
        "upload",
        "title",
        "submit",
        "mockup",
    ]


def test_run_one_aborts_and_records_when_title_fails(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    with pytest.raises(CnError) as exc:
        run_one(
            _scripted_client([], bad_title=True),
            reports,
            goods_id=96,
            preset_id=1208,
            pattern_paths=[_tiny_png(tmp_path / "p.png")],
            base_title="x",
        )
    assert "标题" in str(exc.value)
    job = reports.list_jobs()[0]
    assert "标题" in (job["error"] or "")
    assert "submit" not in [e["step"] for e in reports.list_events(job["id"])]


def test_run_one_aborts_before_upload_when_pattern_count_wrong(tmp_path):
    with pytest.raises(CnError):
        run_one(
            _scripted_client([]),
            ReportStore(tmp_path / "r.db"),
            goods_id=96,
            preset_id=1208,
            pattern_paths=[],
            base_title="x",
        )


def test_publish_and_wait_calls_publish_start_with_confirmation(tmp_path):
    calls: list[str] = []
    client = _scripted_client(calls, publish_done=True)
    reports = ReportStore(tmp_path / "r.db")
    job_id = reports.create_job(96, 1208, "p.png")
    task, items = publish_and_wait(client, reports, job_id=job_id, task_id=20562)

    assert any("publish-start" in c for c in calls)
    assert derive_phase(task) == PHASE_SUCCESS
    assert items and items[0].spu
    job = reports.get_job(job_id)
    assert job["phase"] == PHASE_SUCCESS
    assert job["spu_list"] == "54573174625,57811207982"


def test_run_one_sends_title_prefix_and_blocked_words(tmp_path):
    seen: dict = {}
    client = _scripted_client([], on_title=lambda body: seen.update(body))
    run_one(
        client,
        ReportStore(tmp_path / "r.db"),
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="化妆包",
        title_prefix="【JIT】",
        blocked_words=["促销"],
    )
    assert seen["titlePrefix"] == "【JIT】"
    assert seen["blockedWords"] == ["促销"]


def test_run_one_defaults_to_empty_prefix(tmp_path):
    """不传前缀就发空串,绝不在本地拼。"""
    seen: dict = {}
    client = _scripted_client([], on_title=lambda body: seen.update(body))
    run_one(
        client,
        ReportStore(tmp_path / "r.db"),
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="x",
    )
    assert seen["titlePrefix"] == ""
    assert seen["blockedWords"] == []


def test_cli_run_defaults_to_jit_prefix(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "_make_client",
        lambda: _scripted_client([], on_title=lambda body: seen.update(body)),
    )
    rc = cli.main(
        [
            "run",
            "--goods-id",
            "96",
            "--preset-id",
            "1208",
            "--pattern",
            str(_tiny_png(tmp_path / "p.png")),
            "--base-title",
            "x",
        ]
    )
    assert rc == 0
    assert seen["titlePrefix"] == "【JIT】"


def test_cli_run_accepts_prefix_and_blocked_words(tmp_path, monkeypatch):
    seen: dict = {}
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "_make_client",
        lambda: _scripted_client([], on_title=lambda body: seen.update(body)),
    )
    rc = cli.main(
        [
            "run",
            "--goods-id",
            "96",
            "--preset-id",
            "1208",
            "--pattern",
            str(_tiny_png(tmp_path / "p.png")),
            "--base-title",
            "x",
            "--title-prefix",
            "",
            "--blocked-word",
            "促销",
            "--blocked-word",
            "包邮",
        ]
    )
    assert rc == 0
    assert seen["titlePrefix"] == ""  # 显式传空串表示不要前缀
    assert seen["blockedWords"] == ["促销", "包邮"]


def test_run_one_rejects_unknown_sku_id_before_submit(tmp_path):
    """选错了 SKU 不能一路跑到提交才被平台拒。"""
    calls: list[str] = []
    client = _scripted_client(calls)
    with pytest.raises(CnError) as exc:
        run_one(
            client,
            ReportStore(tmp_path / "r.db"),
            goods_id=96,
            preset_id=1208,
            pattern_paths=[_tiny_png(tmp_path / "p.png")],
            base_title="x",
            sku_ids=(999,),
        )
    assert "SKU" in str(exc.value)
    assert not any("task/submit" in call for call in calls)  # 一个提交请求都没发


def test_run_one_accepts_valid_sku_subset(tmp_path):
    calls: list[str] = []
    result = run_one(
        _scripted_client(calls),
        ReportStore(tmp_path / "r.db"),
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="x",
        sku_ids=(330,),
    )
    assert result.phase in (PHASE_WAIT_PUBLISH, PHASE_SUCCESS)


def test_cli_run_prints_task_and_next_step(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))
    rc = cli.main(
        [
            "run",
            "--goods-id",
            "96",
            "--preset-id",
            "1208",
            "--pattern",
            str(_tiny_png(tmp_path / "p.png")),
            "--base-title",
            "x",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "20562" in out and "待发布" in out and "publish" in out


def test_cli_publish_without_flag_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([]))
    rc = cli.main(["publish", "--job-id", "1"])
    assert rc == 2
    assert "--confirm-publish" in capsys.readouterr().err


def test_cli_publish_refuses_job_already_success(tmp_path, monkeypatch, capsys):
    """已上架的 job 再发布一次 = 对同一任务重复调 publish-start,必须拦在本地。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    calls: list[str] = []
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_SUCCESS)

    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client(calls))
    rc = cli.main(["publish", "--job-id", str(job_id), "--confirm-publish"])

    assert rc == 1
    assert "已经" in capsys.readouterr().err
    assert "publish-start" not in calls  # 一个发布请求都没发出去


def test_cli_publish_allows_force_on_success_job(tmp_path, monkeypatch):
    """--force 是缺口,不是默认行为。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    calls: list[str] = []
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_SUCCESS)

    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client(calls))
    assert cli.main(["publish", "--job-id", str(job_id), "--confirm-publish", "--force"]) == 0
    assert "publish-start" in calls


def test_cli_publish_refuses_when_platform_already_success(tmp_path, monkeypatch, capsys):
    """本地 phase 可能是旧的(上次发布等到超时没落库),发布前按平台真实状态再拦一次。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    calls: list[str] = []
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)  # 本地还停在旧状态

    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client(calls, publish_done=True))
    rc = cli.main(["publish", "--job-id", str(job_id), "--confirm-publish"])

    assert rc == 1
    assert "publish-start" not in calls
    assert "已经" in capsys.readouterr().err


def test_cli_publish_allows_wait_publish_job(tmp_path, monkeypatch):
    """正常的待发布任务不能被守卫误伤。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    calls: list[str] = []
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client(calls))
    assert cli.main(["publish", "--job-id", str(job_id), "--confirm-publish"]) == 0
    assert "publish-start" in calls


def test_cli_status_prints_job(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, phase="WAIT_PUBLISH", task_id=20562)
    rc = cli.main(["status", "--job-id", str(job_id)])
    out = capsys.readouterr().out
    assert rc == 0 and "20562" in out
