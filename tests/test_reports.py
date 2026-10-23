"""报告落库测试。"""

from __future__ import annotations

import sqlite3

from temu_pod.reports import ReportStore


def test_create_and_partial_update(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    job_id = store.create_job(96, 1208, "a.png")
    store.record(job_id, phase="MOCKUP")
    store.record(job_id, task_id=20562)
    job = store.get_job(job_id)
    assert job["phase"] == "MOCKUP"  # 第二次没传 phase,不能被清空
    assert job["task_id"] == 20562


def test_record_ignores_unknown_job(tmp_path):
    ReportStore(tmp_path / "r.db").record(999, phase="X")  # 不抛异常


def test_events_are_ordered(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    job_id = store.create_job(96, 1208, "a.png")
    store.add_event(job_id, "upload", "1 张")
    store.add_event(job_id, "submit", "task=20562")
    assert [e["step"] for e in store.list_events(job_id)] == ["upload", "submit"]


def test_list_jobs_newest_first(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    first = store.create_job(96, 1208, "a.png")
    second = store.create_job(96, 1208, "b.png")
    assert [j["id"] for j in store.list_jobs()] == [second, first]


def test_unknown_job_returns_none(tmp_path):
    assert ReportStore(tmp_path / "r.db").get_job(999) is None


def test_spu_list_roundtrip(tmp_path):
    store = ReportStore(tmp_path / "r.db")
    job_id = store.create_job(96, 1208, "a.png")
    store.record(job_id, spu_list=["54573174625", "54573174626"])
    assert store.get_job(job_id)["spu_list"] == "54573174625,54573174626"


# ---- 计划三 Task 1:批次与列迁移 ----


def test_existing_db_gets_batch_id_column(tmp_path):
    """老库(没有 batch_id)打开后必须自动补列,不能炸。"""
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE jobs (id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,"
        " updated_at TEXT NOT NULL, goods_id INTEGER, preset_id INTEGER, pattern_path TEXT,"
        " gallery_image_id INTEGER, picture_no TEXT, title_cn TEXT, submit_batch_no TEXT,"
        " task_id INTEGER, phase TEXT, spu_list TEXT, error TEXT)"
    )
    conn.commit()
    conn.close()

    reports = ReportStore(path)
    job_id = reports.create_job(96, 1208, "p.png", batch_id=7)
    assert reports.get_job(job_id)["batch_id"] == 7


def test_batch_progress_and_stale_recovery(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    batch_id = reports.create_batch(96, 1208, "化妆包", total=3)
    assert reports.get_batch(batch_id)["status"] == "QUEUED"

    reports.update_batch(batch_id, status="RUNNING", finished=1, failed=1)
    batch = reports.get_batch(batch_id)
    assert (batch["finished"], batch["failed"], batch["total"]) == (1, 1, 3)

    # 进程重启:上次在跑的批次不能永远停在 RUNNING
    assert reports.fail_stale_batches() == 1
    assert reports.get_batch(batch_id)["status"] == "FAILED"


def test_stale_recovery_leaves_finished_batches_alone(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    done = reports.create_batch(96, 1208, "x", total=1)
    reports.update_batch(done, status="DONE", finished=1)
    assert reports.fail_stale_batches() == 0
    assert reports.get_batch(done)["status"] == "DONE"


def test_list_batches_newest_first(tmp_path):
    reports = ReportStore(tmp_path / "r.db")
    first = reports.create_batch(96, 1208, "a", total=1)
    second = reports.create_batch(96, 1208, "b", total=1)
    assert [b["id"] for b in reports.list_batches()] == [second, first]
