"""SQLite 存储层：建表、写入、meta 读写。

每次请求打开一个独立连接（见 :func:`connect`），不跨线程共享连接。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Iterable

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS torrents (
    btih             TEXT PRIMARY KEY,      -- 40 位小写 info_hash，与 tasks.info_hash 关联
    name             TEXT NOT NULL,
    domains          TEXT NOT NULL,         -- JSON 数组（领域 id）
    source           TEXT NOT NULL,
    danger           TEXT NOT NULL,         -- dead | critical
    seeders          INTEGER NOT NULL,
    size_gb          REAL NOT NULL,
    claimed          INTEGER NOT NULL,      -- 0/1
    submitted        INTEGER NOT NULL,      -- 0/1
    claim_count      INTEGER NOT NULL,
    submission_count INTEGER NOT NULL,
    synced_at        INTEGER NOT NULL       -- 最近一次 saveanna 同步时间
);
CREATE INDEX IF NOT EXISTS idx_torrents_danger ON torrents(danger);
CREATE INDEX IF NOT EXISTS idx_torrents_source ON torrents(source);

CREATE TABLE IF NOT EXISTS tasks (
    info_hash      TEXT PRIMARY KEY,
    name           TEXT NOT NULL,
    status         INTEGER NOT NULL,        -- 115 原始数值
    display_status TEXT NOT NULL,           -- failed / downloading / finished ...
    status_text    TEXT NOT NULL,
    percent_done   REAL NOT NULL,
    size           INTEGER NOT NULL,        -- 字节
    url            TEXT NOT NULL,           -- 原始磁力链接
    add_time       INTEGER NOT NULL,
    last_update    INTEGER NOT NULL,
    wp_path_id     TEXT NOT NULL DEFAULT '',
    synced_at      INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_tasks_display_status ON tasks(display_status);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS action_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id     TEXT NOT NULL,
    kind       TEXT NOT NULL,               -- submit（新提交）| retry（失败重试）
    step       TEXT NOT NULL,               -- add | delete
    info_hash  TEXT NOT NULL,
    ok         INTEGER NOT NULL,
    message    TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_action_logs_run ON action_logs(run_id);
"""


def connect(db_path: Any = None) -> sqlite3.Connection:
    path = Path(config.DB_PATH if db_path is None else db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def init_db(db_path: Any = None) -> None:
    with closing(connect(db_path)) as conn:
        conn.executescript(SCHEMA)


# ---- torrents ---------------------------------------------------------------

def torrent_row(t: dict, synced_at: int) -> tuple:
    return (
        t["btih"].lower(),
        str(t.get("name") or ""),
        json.dumps(list(t.get("domains") or [])),
        str(t.get("source") or ""),
        str(t.get("danger") or ""),
        int(t.get("seeders") or 0),
        float(t.get("size_gb") or 0),
        int(bool(t.get("claimed"))),
        int(bool(t.get("submitted"))),
        int(t.get("claim_count") or 0),
        int(t.get("submission_count") or 0),
        synced_at,
    )


def replace_torrents(conn: sqlite3.Connection, torrents: Iterable[dict], synced_at: int) -> int:
    """用最新快照整体替换种子表（站点每小时全量更新，无需保留历史）。"""
    rows = [torrent_row(t, synced_at) for t in torrents]
    with conn:
        conn.execute("DELETE FROM torrents")
        conn.executemany("INSERT INTO torrents VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    return len(rows)


def focused_hashes(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT btih FROM torrents")}


def torrents_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM torrents").fetchone()[0]


# ---- tasks -----------------------------------------------------------------

def task_row(t: dict, synced_at: int) -> tuple:
    return (
        t["info_hash"].lower(),
        str(t.get("name") or ""),
        int(t.get("status") or 0),
        str(t.get("display_status") or ""),
        str(t.get("status_text") or ""),
        float(t.get("percentDone") or 0),
        int(t.get("size") or 0),
        str(t.get("url") or ""),
        int(t.get("add_time") or 0),
        int(t.get("last_update") or 0),
        str(t.get("wp_path_id") or ""),
        synced_at,
    )


def upsert_tasks(conn: sqlite3.Connection, tasks: Iterable[dict], synced_at: int) -> int:
    rows = [task_row(t, synced_at) for t in tasks]
    with conn:
        conn.executemany(
            """
            INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(info_hash) DO UPDATE SET
                name=excluded.name, status=excluded.status,
                display_status=excluded.display_status, status_text=excluded.status_text,
                percent_done=excluded.percent_done, size=excluded.size, url=excluded.url,
                add_time=excluded.add_time, last_update=excluded.last_update,
                wp_path_id=excluded.wp_path_id, synced_at=excluded.synced_at
            """,
            rows,
        )
    return len(rows)


def delete_tasks_not_synced(conn: sqlite3.Connection, synced_at: int) -> int:
    """删除某次同步未再出现的任务（该次同步已完整覆盖 SaveAnna 任务区间时调用）。"""
    with conn:
        cur = conn.execute("DELETE FROM tasks WHERE synced_at < ?", (synced_at,))
        return cur.rowcount


def tasks_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]


# ---- meta -------------------------------------------------------------------

def meta_get(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return default if row is None else row[0]


def meta_get_json(conn: sqlite3.Connection, key: str, default: Any = None) -> Any:
    value = meta_get(conn, key)
    return default if value is None else json.loads(value)


def meta_set(conn: sqlite3.Connection, mapping: dict[str, Any]) -> None:
    with conn:
        conn.executemany(
            "INSERT INTO meta VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            [(k, str(v)) for k, v in mapping.items()],
        )


# ---- action_logs --------------------------------------------------------------

def add_logs(conn: sqlite3.Connection, rows: Iterable[tuple]) -> None:
    """rows: (run_id, kind, step, info_hash, ok, message, created_at)"""
    with conn:
        conn.executemany("INSERT INTO action_logs (run_id, kind, step, info_hash, ok, message, created_at) VALUES (?,?,?,?,?,?,?)", rows)
