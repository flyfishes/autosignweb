"""SQLite 结果存储：记录每次任务执行结果，供 Web 端查询。"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path

from .config import PROJECT_ROOT, get_settings
from .models import TaskResult, RunStatus

_LOCK = threading.Lock()


class ResultStore:
    def __init__(self) -> None:
        data_dir = PROJECT_ROOT / get_settings().paths.get("data_dir", "data")
        data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = data_dir / "results.db"
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with _LOCK, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    message TEXT,
                    steps TEXT,
                    screenshot TEXT,
                    started_at TEXT,
                    finished_at TEXT,
                    duration_ms INTEGER DEFAULT 0
                )
                """
            )

    def save(self, result: TaskResult) -> int:
        with _LOCK, self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO runs
                  (task_name, status, message, steps, screenshot, started_at, finished_at, duration_ms)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    result.task_name,
                    result.status.value,
                    result.message,
                    json.dumps(result.steps, ensure_ascii=False),
                    result.screenshot,
                    result.started_at,
                    result.finished_at,
                    result.duration_ms,
                ),
            )
            return int(cur.lastrowid)

    def list(self, task_name: str | None = None, limit: int = 50) -> list[dict]:
        with _LOCK, self._connect() as conn:
            if task_name:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE task_name = ? ORDER BY id DESC LIMIT ?",
                    (task_name, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)
                ).fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item["steps"] = json.loads(item.get("steps") or "[]")
            result.append(item)
        return result

    def clear(self) -> None:
        with _LOCK, self._connect() as conn:
            conn.execute("DELETE FROM runs")


_STORE: ResultStore | None = None


def get_store() -> ResultStore:
    global _STORE
    if _STORE is None:
        _STORE = ResultStore()
    return _STORE
