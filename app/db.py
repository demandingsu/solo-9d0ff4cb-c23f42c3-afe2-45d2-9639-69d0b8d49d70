"""SQLite 持久化层（标准库 sqlite3，每请求一个连接，WAL 模式）。"""
from __future__ import annotations

import json
import math
import os
import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

DB_PATH = os.environ.get("TABLET_DB_PATH", "data/tablet.db")

SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS songs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    title         TEXT NOT NULL,
    tuning        TEXT NOT NULL,            -- JSON: 六根弦空弦音高
    max_fret      INTEGER NOT NULL,
    max_span      INTEGER NOT NULL,
    current_run_id INTEGER,                 -- 最近一次成功重排
    current_run_version INTEGER NOT NULL DEFAULT 0,
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')),
    updated_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE TABLE IF NOT EXISTS notes (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    song_id       INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    seq           INTEGER NOT NULL,         -- 音序号，按创建顺序
    pitch         INTEGER NOT NULL,
    start_beat    REAL NOT NULL,
    end_beat      REAL NOT NULL,
    fixed_string  INTEGER,
    fixed_fret    INTEGER,
    cur_string    INTEGER,
    cur_fret      INTEGER,
    UNIQUE (song_id, seq)
);

CREATE INDEX IF NOT EXISTS idx_notes_song ON notes(song_id, seq);

CREATE TABLE IF NOT EXISTS runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    song_id       INTEGER NOT NULL REFERENCES songs(id) ON DELETE CASCADE,
    status        TEXT NOT NULL,            -- ok | infeasible
    request       TEXT NOT NULL,            -- JSON 快照
    result        TEXT NOT NULL,            -- JSON 结果
    created_at    TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now'))
);

CREATE INDEX IF NOT EXISTS idx_runs_song ON runs(song_id, id DESC);
"""


def _connect() -> sqlite3.Connection:
    directory = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(directory, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(SCHEMA)


def finite_float(value: Any) -> float | None:
    """把读出的拍位归一为有限 float；非有限值（旧库中可能由 1e309 写成 Inf）返回 None。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value):
        return float(value)
    return None


def sanitize_json(value: Any) -> Any:
    """递归把 JSON 结构里的非有限浮点（Infinity/NaN）换成 None，保证响应可序列化。"""
    if isinstance(value, dict):
        return {k: sanitize_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [sanitize_json(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def safe_json_loads(text: str) -> Any:
    """解析 runs 表里的 JSON 快照，并清洗其中的非有限拍位。"""
    return sanitize_json(json.loads(text))


@contextmanager
def connection() -> Iterator[sqlite3.Connection]:
    conn = _connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def row_to_song(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "strings": json.loads(row["tuning"]),
        "max_fret": row["max_fret"],
        "max_span": row["max_span"],
        "current_run_id": row["current_run_id"],
        "current_run_version": row["current_run_version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def row_to_note(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "seq": row["seq"],
        "pitch": row["pitch"],
        # 旧库可能写入了 Inf（如止拍 1e309 溢出）；对外统一显示为 null，
        # 由 API 层列出待补拍的音符，而不是让详情接口 500。
        "start_beat": finite_float(row["start_beat"]),
        "end_beat": finite_float(row["end_beat"]),
        "fixed": (
            {"string": row["fixed_string"], "fret": row["fixed_fret"]}
            if row["fixed_string"] is not None and row["fixed_fret"] is not None
            else None
        ),
        "current": (
            {"string": row["cur_string"], "fret": row["cur_fret"]}
            if row["cur_string"] is not None and row["cur_fret"] is not None
            else None
        ),
    }
