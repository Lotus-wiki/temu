"""单件编排测试:用可编排的 MockTransport 串起整条链路。"""

from __future__ import annotations

import json

import httpx
import pytest
from helpers import FIXTURES, _fixture, _tiny_png, make_client

from temu_pod import cli
from temu_pod.cn_client import CnError
from temu_pod.pipeline import PublishUncertain, publish_and_wait, run_one, sync_job
from temu_pod.reports import ReportStore
from temu_pod.tasks import PHASE_PUBLISHING, PHASE_SUCCESS, PHASE_WAIT_PUBLISH, derive_phase


def _json(name: str) -> dict:
    return _fixture(name)


_PICTURE_NOS = ["TJ261023G222TX158AGY", "TJ261023G222TX12QE4H"]


def _scripted_client(
    calls: list[str],
    *,
    bad_title: bool = False,
    publish_done: bool = False,
    publish_in_progress: bool = False,
    fail_task_page_after_publish: bool = False,
    on_title=None,
    fail_second_title: bool = False,
    shelf_init_data: dict | None = None,
    preset_detail_data: dict | None = None,
    custom_templates: list | None = None,
    on_submit=None,
):
    """按路径分派,返回夹具里那份真实形状的响应。

    on_title:收到标题请求体时回调(用于断言前缀/违禁词确实发出去了)。
    fail_second_title:第二次及以后的标题请求返回 success=False(串行失败隔离用)。
    shelf_init_data:替换 shelf/init 的 data(地垫没有系统模板,需要空列表)。
    preset_detail_data:替换 preset/detail 的 data(地垫快照带规格绑定图)。
    custom_templates:自建模板选项接口返回的数组(没有就返回空)。
    on_submit:收到提交体时回调,用于断言模板确实进了请求。
    fail_task_page_after_publish:发布请求发出后连接断掉(结果未知场景)。
    """
    title_data = _json("title_generate.response.json")
    if bad_title:
        for row in title_data["data"]["rows"]:
            row["success"] = False
            row["errorMessage"] = "生成失败"

    # 标题接口只会为本次上传的图返回标题,所以记录一下 confirm 过的图号
    confirmed: list[str] = []

    def _task_record(status: str) -> dict:
        published = status == "done"
        publish_ok = 2 if published else 1 if status == "publishing" else 0
        listing = "SUCCESS" if published else "PROCESSING" if status == "publishing" else "WAIT_PUBLISH"
        return {
            "taskId": 20562,
            "goodsId": 96,
            "storeId": 1216,
            "totalCount": 2,
            "mockupSuccessCount": 2,
            "publishSuccessCount": publish_ok,
            "successCount": publish_ok,
            "failedCount": 0,
            "listingStatus": listing,
            "tabCode": "ALL",
            "content": "",
        }

    # 真实流转:发布前 WAIT_PUBLISH,publish-start 之后才 SUCCESS。
    # publish_done=True 表示"这个任务在平台侧已经上架过了"(用于防重入用例)。
    state = {
        "status": "done" if publish_done else "publishing" if publish_in_progress else "wait"
    }
    title_calls = {"n": 0}

    storage = _json("gallery_storage.response.json")
    shelf_init = _json("shelf_init.response.json")
    preset_detail = preset_detail_data if preset_detail_data is not None else _json("preset_detail.response.json")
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
            if shelf_init_data is not None:
                return httpx.Response(200, json={"code": 0, "data": shelf_init_data})
            return httpx.Response(200, json=shelf_init)
        if path.endswith("/merchant/mockup-templates/options"):
            return httpx.Response(200, json={"code": 0, "data": custom_templates or []})
        if path.endswith("/merchant/selection/shelf/preset/detail"):
            return httpx.Response(200, json=preset_detail)
        if path.endswith("/detail") and "/goods/" in path:
            return httpx.Response(200, json=goods_detail)
        if path.endswith("/merchant/selection/shelf/task/submit"):
            if on_submit is not None:
                on_submit(json.loads(request.content))
            return httpx.Response(200, json=_json("submit.response.json"))
        if path.endswith("/merchant/task/publish-start"):
            calls.append("publish-start")
            state["status"] = "done"
            return httpx.Response(200, json={"code": 0, "data": None})
        if path.endswith("/merchant/task/publish-items"):
            return httpx.Response(200, json=_json("publish_items.response.json"))
        if path.endswith("/merchant/task/page"):
            if fail_task_page_after_publish and state["status"] == "done":
                # 发布请求已经发出去、平台也在处理,但查询连接断了
                raise httpx.ReadError("connection reset", request=request)
            return httpx.Response(
                200,
                json={
                    "code": 0,
                    "data": {"tabs": [], "page": {"records": [_task_record(state["status"])]}},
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
    task, items = publish_and_wait(
        client, reports, job_id=job_id, task_id=20562, interval_s=0.01
    )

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


# ---- 自建套图模板:地垫在 shelf/init 里没有模板 ----

def _init_without_templates() -> dict:
    """地垫的真实形状:mockupTemplates 是空数组。"""
    data = json.loads(json.dumps(_json("shelf_init.response.json")["data"]))
    data["mockupTemplates"] = []
    data["goods"] = {"goodsId": 95, "goodsTitle": "0.8cm 厚 法兰绒 矩形地垫"}
    return data


def _custom_options_payload() -> list:
    return json.loads(
        (FIXTURES / "mockup_templates_options.response.json").read_text(encoding="utf-8")
    )


def test_run_one_submits_custom_template_when_no_system_template(tmp_path):
    """这是用户报的那条错:地垫没有系统模板,提交时会被"没有选模板"拦下。"""
    submitted: dict = {}
    calls: list[str] = []
    client = _scripted_client(
        calls,
        shelf_init_data=_init_without_templates(),
        preset_detail_data=_json("preset_detail_mattress.response.json"),
        custom_templates=_custom_options_payload(),
        on_submit=lambda body: submitted.update(body),
    )

    result = run_one(
        client,
        ReportStore(tmp_path / "r.db"),
        goods_id=95,
        preset_id=1226,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="地垫",
        template_ids=(2070,),
        sku_ids=(350, 351, 352, 371),
    )

    assert result.publish_ready is True
    templates = submitted["mockupTemplates"]
    assert [t["templateId"] for t in templates] == [2070]
    assert templates[0]["templateKey"] == "merchant-template-2070"
    assert len(templates[0]["images"]) == 13  # 9 轮播 + 4 SKU 预览
    assert len(submitted["carouselOrders"]) == 9
    assert len(submitted["replacementImages"]) == 4
    assert [r["skuKey"] for r in submitted["replacementImages"]] == [
        "SPEC_DRAFT:SOURCE:110:261", "SPEC_DRAFT:SOURCE:110:262",
        "SPEC_DRAFT:SOURCE:110:263", "SPEC_DRAFT:SOURCE:110:300",
    ]
    assert any("mockup-templates/options" in call for call in calls)


def test_run_one_explains_missing_template_instead_of_submitting(tmp_path):
    """没配模板时本地就拦下,并说清账号下有哪些自建模板可用。"""
    calls: list[str] = []
    with pytest.raises(CnError) as exc:
        run_one(
            _scripted_client(
                calls,
                shelf_init_data=_init_without_templates(),
                custom_templates=_custom_options_payload(),
            ),
            ReportStore(tmp_path / "r.db"),
            goods_id=95,
            preset_id=1226,
            pattern_paths=[_tiny_png(tmp_path / "p.png")],
            base_title="地垫",
        )
    message = str(exc.value)
    assert "没有选模板" in message
    assert "2070" in message and "矩形地垫2" in message
    assert not any("task/submit" in call for call in calls)


def test_cli_run_passes_template_id(tmp_path, monkeypatch):
    """--template-id 是地垫唯一的出路:必须真的传进 run_one。"""
    submitted: dict = {}
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        cli,
        "_make_client",
        lambda: _scripted_client(
            [],
            shelf_init_data=_init_without_templates(),
            custom_templates=_custom_options_payload(),
            on_submit=lambda body: submitted.update(body),
        ),
    )
    rc = cli.main(
        [
            "run",
            "--goods-id",
            "95",
            "--preset-id",
            "1226",
            "--pattern",
            str(_tiny_png(tmp_path / "p.png")),
            "--base-title",
            "地垫",
            "--template-id",
            "2070",
        ]
    )
    assert rc == 0
    assert [t["templateId"] for t in submitted["mockupTemplates"]] == [2070]


def test_run_one_skips_template_lookup_when_system_templates_exist(tmp_path):
    """有系统模板时不额外打模板接口,省一次请求。"""
    calls: list[str] = []
    run_one(
        _scripted_client(calls),
        ReportStore(tmp_path / "r.db"),
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "p.png")],
        base_title="化妆包",
    )
    assert not any("mockup-templates/options" in call for call in calls)


def test_publish_and_wait_reports_uncertain_when_polling_breaks(tmp_path):
    """发布请求已经发出去了,查询结果时断网:不能判成失败,更不能自动重发。

    真实事故(2026-10-24 job 9):publish-start 成功、平台 15:44 就上架了,
    但轮询连接被重置,本地一直停在 WAIT_PUBLISH,用户以为发布没成功。
    """
    calls: list[str] = []
    reports = ReportStore(tmp_path / "r.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

    client = _scripted_client(calls, fail_task_page_after_publish=True)
    with pytest.raises(PublishUncertain) as exc:
        publish_and_wait(client, reports, job_id=job_id, task_id=20562, interval_s=0.01)

    assert "sync" in str(exc.value)  # 告诉用户下一步怎么核对
    assert any("publish-start" in c for c in calls)  # 请求确实发出去了
    job = reports.get_job(job_id)
    assert job["phase"] == PHASE_WAIT_PUBLISH  # 没被误判成失败
    assert not job["spu_list"]
    steps = [e["step"] for e in reports.list_events(job_id)]
    assert steps == ["publish", "publish-unknown"]


def test_sync_job_fills_phase_and_spu_from_platform(tmp_path):
    """本地停在待发布、平台其实已上架:sync 要把结果补回来。"""
    reports = ReportStore(tmp_path / "r.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

    job = sync_job(_scripted_client([], publish_done=True), reports, job_id=job_id)

    assert job["phase"] == PHASE_SUCCESS
    assert job["spu_list"] == "54573174625,57811207982"
    assert [e["step"] for e in reports.list_events(job_id)] == ["sync"]


def test_sync_job_refreshes_phase_while_publishing(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

    job = sync_job(_scripted_client([], publish_in_progress=True), reports, job_id=job_id)

    assert job["phase"] == PHASE_PUBLISHING
    assert not job["spu_list"]


def test_sync_job_requires_task_id(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    job_id = reports.create_job(96, 1208, "p.png")
    with pytest.raises(CnError):
        sync_job(_scripted_client([]), reports, job_id=job_id)


def test_cli_publish_reports_unknown_result_without_saying_failed(
    tmp_path, monkeypatch, capsys
):
    """断线时 CLI 必须说"结果未知",不能打"发布失败"——那会诱导用户重发。"""
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

    monkeypatch.setattr(cli, "PUBLISH_POLL_INTERVAL_S", 0.01)
    monkeypatch.setattr(
        cli, "_make_client", lambda: _scripted_client([], fail_task_page_after_publish=True)
    )
    rc = cli.main(["publish", "--job-id", str(job_id), "--confirm-publish"])

    err = capsys.readouterr().err
    assert rc == 3  # 与"明确失败"(1)区分开,脚本能据此决定要不要重试
    assert "结果未知" in err
    assert "发布失败" not in err
    assert "sync" in err


def test_cli_sync_restores_state_from_platform(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    reports = ReportStore(tmp_path / "temu-pod.db")
    job_id = reports.create_job(96, 1208, "p.png")
    reports.record(job_id, task_id=20562, phase=PHASE_WAIT_PUBLISH)

    monkeypatch.setattr(cli, "_make_client", lambda: _scripted_client([], publish_done=True))
    assert cli.main(["sync", "--job-id", str(job_id)]) == 0

    out = capsys.readouterr().out
    assert PHASE_SUCCESS in out
    assert "54573174625" in out
    assert reports.get_job(job_id)["phase"] == PHASE_SUCCESS
