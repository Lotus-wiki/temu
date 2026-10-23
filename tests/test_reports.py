"""报告落库测试。"""

from __future__ import annotations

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
