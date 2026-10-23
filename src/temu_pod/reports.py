"""任务报告落库:SQLite,stdlib sqlite3,不引 ORM。"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    goods_id INTEGER,
    preset_id INTEGER,
    pattern_path TEXT,
    gallery_image_id INTEGER,
    picture_no TEXT,
    title_cn TEXT,
    submit_batch_no TEXT,
    task_id INTEGER,
    phase TEXT,
    spu_list TEXT,
    error TEXT
);
CREATE TABLE IF NOT EXISTS job_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    step TEXT NOT NULL,
    detail TEXT
);
"""

_SCHEMA_BATCHES = """
CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    goods_id INTEGER,
    preset_id INTEGER,
    base_title TEXT,
    total INTEGER NOT NULL DEFAULT 0,
    finished INTEGER NOT NULL DEFAULT 0,
    failed INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'QUEUED'
);
"""

# 可以被 record() 更新的列;其余字段由 create_job 写入
_UPDATABLE = (
    "gallery_image_id",
    "picture_no",
    "title_cn",
    "submit_batch_no",
    "task_id",
    "phase",
    "spu_list",
    "error",
)

# update_batch 可写的列(白名单,避免 SQL 注入式拼键)
_UPDATABLE_BATCH = ("status", "finished", "failed", "total", "base_title")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, decl: str) -> None:
    """CREATE TABLE IF NOT EXISTS 不会给已存在的老表补列,这里显式检查一次。"""
    existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")


class ReportStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            conn.executescript(_SCHEMA_BATCHES)
            # CREATE TABLE IF NOT EXISTS 不会给老库补列,必须显式检查
            _ensure_column(conn, "jobs", "batch_id", "INTEGER")

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self._path)
        conn.row_factory = sqlite3.Row
        return conn

    def create_job(
        self, goods_id: int, preset_id: int, pattern_path: str, batch_id: int | None = None
    ) -> int:
        now = _now()
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO jobs (created_at, updated_at, goods_id, preset_id, pattern_path,"
                " batch_id) VALUES (?, ?, ?, ?, ?, ?)",
                (now, now, goods_id, preset_id, str(pattern_path), batch_id),
            )
            return int(cursor.lastrowid or 0)

    def record(self, job_id: int, **fields) -> None:
        """只更新传进来的非 None 字段,免得后来的步骤把先前的信息清空。"""
        updates: dict[str, object] = {}
        for key, value in fields.items():
            if key not in _UPDATABLE or value is None:
                continue
            if isinstance(value, (list, tuple)):
                value = ",".join(str(v) for v in value)
            updates[key] = value
        if not updates:
            return

        assignments = ", ".join(f"{key}=?" for key in updates)
        params = [*updates.values(), _now(), job_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE jobs SET {assignments}, updated_at=? WHERE id=?",  # noqa: S608
                params,
            )

    def add_event(self, job_id: int, step: str, detail: str = "") -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO job_events (job_id, created_at, step, detail) VALUES (?, ?, ?, ?)",
                (job_id, _now(), step, detail),
            )

    def get_job(self, job_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_jobs(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def list_events(self, job_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM job_events WHERE job_id=? ORDER BY id ASC", (job_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    # ---- 批次 ----

    def create_batch(
        self, goods_id: int, preset_id: int, base_title: str, total: int
    ) -> int:
        now = _now()
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT INTO batches (created_at, updated_at, goods_id, preset_id, base_title,"
                " total, finished, failed, status) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 'QUEUED')",
                (now, now, goods_id, preset_id, base_title, total),
            )
            return int(cursor.lastrowid or 0)

    def update_batch(self, batch_id: int, **fields) -> None:
        updates: dict[str, object] = {}
        for key, value in fields.items():
            if key not in _UPDATABLE_BATCH or value is None:
                continue
            updates[key] = value
        if not updates:
            return

        assignments = ", ".join(f"{key}=?" for key in updates)
        params = [*updates.values(), _now(), batch_id]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE batches SET {assignments}, updated_at=? WHERE id=?",  # noqa: S608
                params,
            )

    def get_batch(self, batch_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM batches WHERE id=?", (batch_id,)).fetchone()
        return dict(row) if row is not None else None

    def list_batches(self, limit: int = 20) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM batches ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(row) for row in rows]

    def list_jobs_of_batch(self, batch_id: int) -> list[dict]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE batch_id=? ORDER BY id ASC", (batch_id,)
            ).fetchall()
        return [dict(row) for row in rows]

    def fail_stale_batches(self) -> int:
        """进程重启时把上次残留的 RUNNING 批次标 FAILED,返回处理条数。"""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE batches SET status='FAILED', updated_at=? WHERE status='RUNNING'",
                (_now(),),
            )
            return int(cursor.rowcount)