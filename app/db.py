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
    synced_at      INTEGER NOT NULL,
    file_id        TEXT NOT NULL DEFAULT '' -- 下载结果的 115 文件 / 目录 id（delete_file_id），单独分享时用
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

CREATE TABLE IF NOT EXISTS shares (
    share_code       TEXT PRIMARY KEY,       -- 115 分享码
    share_url        TEXT NOT NULL DEFAULT '',
    receive_code     TEXT NOT NULL DEFAULT '', -- 提取码
    share_duration   INTEGER NOT NULL DEFAULT 0,  -- 115 原始值，-1 = 长期
    share_ex_time    INTEGER NOT NULL DEFAULT 0,  -- -1 = 永不过期，其余为到期时间戳
    share_state      INTEGER NOT NULL DEFAULT 0,  -- 115 原始值：0 处理中 / 1 正常 / 4 已取消 / 6 违规 / 7 已过期
    share_state_text TEXT NOT NULL DEFAULT '',
    have_vio         INTEGER NOT NULL DEFAULT -1, -- 115 的 have_vio_file：1 = 含对匿名访客隐藏的违规文件；-1 = 未检查
    share_title      TEXT NOT NULL DEFAULT '',
    folder_count     INTEGER NOT NULL DEFAULT 0,
    file_size        INTEGER NOT NULL DEFAULT 0,  -- 字节
    wp_path_id       TEXT NOT NULL DEFAULT '',     -- 分享所在目录
    created_at       INTEGER NOT NULL,
    checked_at       INTEGER NOT NULL DEFAULT 0,   -- 最近一次从 115 刷新状态的时间
    claimed          INTEGER NOT NULL DEFAULT 0    -- 本工具本地标记：用户已完成认领
);
-- 每个种子当前所属的分享（重新分享时覆盖）。独立成表，避免被种子表的整表替换冲掉
CREATE TABLE IF NOT EXISTS share_items (
    btih        TEXT PRIMARY KEY,
    share_code  TEXT NOT NULL,
    cid         TEXT NOT NULL,                    -- 115 文件 / 目录 id
    name        TEXT NOT NULL DEFAULT '',
    shared_at   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_share_items_code ON share_items(share_code);
"""

# 已有库的增量迁移：(表, 列, 列定义)。init_db 里缺哪列就补哪列
MIGRATIONS = [
    ("tasks", "file_id", "TEXT NOT NULL DEFAULT ''"),
    ("shares", "have_vio", "INTEGER NOT NULL DEFAULT -1"),
    ("shares", "claimed", "INTEGER NOT NULL DEFAULT 0"),
]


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
        for table, column, ddl in MIGRATIONS:
            if column not in {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
        # 早期版本把 updateshare（不返回链接）的空 share_url 写进了库：链接就是前缀加分享码，补上
        conn.execute("UPDATE shares SET share_url = ? || share_code WHERE share_url = ''", (config.SHARE_LINK_BASE,))
        conn.commit()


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
        str(t.get("delete_file_id") or t.get("file_id") or ""),
    )


def upsert_tasks(conn: sqlite3.Connection, tasks: Iterable[dict], synced_at: int) -> int:
    rows = [task_row(t, synced_at) for t in tasks]
    with conn:
        conn.executemany(
            """
            INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(info_hash) DO UPDATE SET
                name=excluded.name, status=excluded.status,
                display_status=excluded.display_status, status_text=excluded.status_text,
                percent_done=excluded.percent_done, size=excluded.size, url=excluded.url,
                add_time=excluded.add_time, last_update=excluded.last_update,
                wp_path_id=excluded.wp_path_id, synced_at=excluded.synced_at, file_id=excluded.file_id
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


# ---- 链接分享 ------------------------------------------------------------------

SHARE_COLUMNS = ("share_code", "share_url", "receive_code", "share_duration", "share_ex_time", "share_state",
                 "share_state_text", "share_title", "folder_count", "file_size")
_SHARE_INT = {"share_duration", "share_ex_time", "share_state", "folder_count", "file_size"}


def upsert_shares(conn: sqlite3.Connection, shares: Iterable[dict], created_at: int | None = None,
                  checked_at: int | None = None) -> int:
    """写入 / 更新分享记录。新建的补 created_at；刷新状态时补 checked_at。不改 have_vio（见 set_share_vio）。"""
    rows = []
    for s in shares:
        r = {k: (int(s.get(k) or 0) if k in _SHARE_INT else str(s.get(k) or "")) for k in SHARE_COLUMNS}
        r["wp_path_id"] = str(s.get("wp_path_id") or "")
        r["created_at"] = int(s.get("created_at") or created_at or 0)
        r["checked_at"] = int(checked_at if checked_at is not None else s.get("checked_at") or 0)
        rows.append(r)
    with conn:
        conn.executemany(
            """
            INSERT INTO shares (share_code, share_url, receive_code, share_duration, share_ex_time, share_state,
                                share_state_text, share_title, folder_count, file_size, wp_path_id, created_at, checked_at)
            VALUES (:share_code, :share_url, :receive_code, :share_duration, :share_ex_time, :share_state,
                    :share_state_text, :share_title, :folder_count, :file_size, :wp_path_id, :created_at, :checked_at)
            ON CONFLICT(share_code) DO UPDATE SET
                share_url=excluded.share_url, receive_code=excluded.receive_code,
                share_duration=excluded.share_duration, share_ex_time=excluded.share_ex_time,
                share_state=excluded.share_state, share_state_text=excluded.share_state_text,
                share_title=excluded.share_title, folder_count=excluded.folder_count, file_size=excluded.file_size,
                checked_at=excluded.checked_at
            """, rows)
    return len(rows)


def set_share_vio(conn: sqlite3.Connection, share_code: str, have_vio: int, checked_at: int | None = None) -> None:
    """记录某个分享是否含对匿名访客隐藏的文件（115 的 have_vio_file：1 含 / 0 不含 / -1 未知）。"""
    with conn:
        conn.execute("UPDATE shares SET have_vio = ?, checked_at = COALESCE(?, checked_at) WHERE share_code = ?",
                     (int(have_vio), checked_at, share_code))


def set_share_state(conn: sqlite3.Connection, share_code: str, state: int, text: str,
                    checked_at: int | None = None) -> None:
    """更新某个分享的状态（如在 115 上取消后记为「已取消」）。"""
    with conn:
        conn.execute("UPDATE shares SET share_state = ?, share_state_text = ?, checked_at = COALESCE(?, checked_at) "
                     "WHERE share_code = ?", (int(state), text, checked_at, share_code))


def mark_shares_claimed(conn: sqlite3.Connection, share_codes: Iterable[str] | None = None) -> int:
    """标记正常且不含隐藏文件的分享为已认领，返回本次新标记的数量。None 表示全部符合条件的分享。"""
    with conn:
        if share_codes is None:
            result = conn.execute(
                "UPDATE shares SET claimed = 1 WHERE claimed = 0 AND share_state = 1 AND have_vio = 0")
        else:
            codes = list(dict.fromkeys(str(code) for code in share_codes))
            if not codes:
                return 0
            placeholders = ",".join("?" for _ in codes)
            result = conn.execute(
                f"UPDATE shares SET claimed = 1 WHERE claimed = 0 AND share_state = 1 AND have_vio = 0 "
                f"AND share_code IN ({placeholders})", codes)
    return result.rowcount


def upsert_share_items(conn: sqlite3.Connection, items: Iterable[dict], shared_at: int) -> int:
    """记录种子所属的分享。items: {btih, share_code, cid, name}"""
    rows = [(str(i["btih"]).lower(), str(i["share_code"]), str(i.get("cid") or ""),
             str(i.get("name") or ""), shared_at) for i in items]
    with conn:
        conn.executemany(
            """
            INSERT INTO share_items (btih, share_code, cid, name, shared_at) VALUES (?,?,?,?,?)
            ON CONFLICT(btih) DO UPDATE SET share_code=excluded.share_code, cid=excluded.cid,
                                            name=excluded.name, shared_at=excluded.shared_at
            """, rows)
    return len(rows)
