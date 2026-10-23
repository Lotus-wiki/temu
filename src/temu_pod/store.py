"""SQLite 持久化。只负责本地状态,不碰网络。"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path

from temu_pod.models import Tokens

_SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
  name TEXT PRIMARY KEY,
  access_token TEXT NOT NULL,
  refresh_token TEXT NOT NULL,
  access_expires_at TEXT,
  refresh_expires_at TEXT
)
"""


def _to_text(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _from_text(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


class Store:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path)

    def save_tokens(self, account: str, tokens: Tokens) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts (name, access_token, refresh_token,
                                      access_expires_at, refresh_expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                  access_token = excluded.access_token,
                  refresh_token = excluded.refresh_token,
                  access_expires_at = excluded.access_expires_at,
                  refresh_expires_at = excluded.refresh_expires_at
                """,
                (
                    account,
                    tokens.access_token,
                    tokens.refresh_token,
                    _to_text(tokens.access_expires_at),
                    _to_text(tokens.refresh_expires_at),
                ),
            )

    def load_tokens(self, account: str) -> Tokens | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT access_token, refresh_token, access_expires_at, refresh_expires_at "
                "FROM accounts WHERE name = ?",
                (account,),
            ).fetchone()
        if row is None:
            return None
        return Tokens(
            access_token=row[0],
            refresh_token=row[1],
            access_expires_at=_from_text(row[2]),
            refresh_expires_at=_from_text(row[3]),
        )
