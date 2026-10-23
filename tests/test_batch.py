"""串行批次编排测试。"""

from __future__ import annotations

import pytest
from helpers import _tiny_png
from test_pipeline import _scripted_client

from temu_pod import cli
from temu_pod.batch import run_batch
from temu_pod.cn_client import CnError
from temu_pod.reports import ReportStore


def test_batch_continues_after_single_failure(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    client = _scripted_client([], fail_second_title=True)

    result = run_batch(
        client,
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "a.png"), _tiny_png(tmp_path / "b.png")],
        base_title="x",
    )

    assert [item.ok for item in result.items] == [True, False]
    assert result.items[1].error  # 失败原因留在 item 上
    assert result.failed == 1
    assert result.succeeded == 1

    batch = reports.get_batch(result.batch_id)
    assert (batch["finished"], batch["failed"], batch["status"]) == (2, 1, "DONE")
    assert len(reports.list_jobs()) == 2  # 每张图一个 job


def test_batch_rejects_empty_input(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    with pytest.raises(CnError, match="至少要有一张"):
        run_batch(
            _scripted_client([]),
            reports,
            goods_id=96,
            preset_id=1208,
            pattern_paths=[],
            base_title="x",
        )
    assert reports.list_batches() == []


def test_batch_calls_on_item_progressively(tmp_path):
    seen: list[bool] = []
    reports = ReportStore(tmp_path / "r.db")
    run_batch(
        _scripted_client([], fail_second_title=True),
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "a.png"), _tiny_png(tmp_path / "b.png")],
        base_title="x",
        on_item=lambda item: seen.append(item.ok),
    )
    assert seen == [True, False]


def test_batch_jobs_are_linked_to_batch(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    result = run_batch(
        _scripted_client([]),
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "a.png")],
        base_title="x",
    )
    jobs = reports.list_jobs_of_batch(result.batch_id)
    assert len(jobs) == 1
    assert jobs[0]["id"] == result.items[0].job_id


def test_cli_batch_runs_and_reports_each_item(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("TEMU_POD_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        cli, "_make_client", lambda: _scripted_client([], fail_second_title=True)
    )
    rc = cli.main(
        [
            "batch",
            "--goods-id",
            "96",
            "--preset-id",
            "1208",
            "--pattern",
            str(_tiny_png(tmp_path / "a.png")),
            "--pattern",
            str(_tiny_png(tmp_path / "b.png")),
            "--base-title",
            "x",
        ]
    )
    out = capsys.readouterr().out
    assert rc == 0
    assert "成功 1 件,失败 1 件" in out
    assert "publish --job-id" in out  # 成功的那件给出下一步


def test_batch_failure_points_at_its_own_job_not_previous_batch(tmp_path):
    """失败件必须指向本批次的 job,不能把上一批的认成自己的。"""
    reports = ReportStore(tmp_path / "r.db")
    first = run_batch(
        _scripted_client([]),
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[_tiny_png(tmp_path / "a.png")],
        base_title="x",
    )
    bad = tmp_path / "bad.gif"
    bad.write_bytes(b"GIF89a")

    second = run_batch(
        _scripted_client([]),
        reports,
        goods_id=96,
        preset_id=1208,
        pattern_paths=[bad],
        base_title="x",
    )
    assert second.items[0].ok is False
    assert second.items[0].job_id != first.items[0].job_id
    # 失败原因也落在这个 job 上,报告页才能显示
    assert reports.get_job(second.items[0].job_id)["error"]
