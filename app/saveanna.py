"""saveanna 保存进度同步：拉取 data.json，只保留死种/濒危，整体替换种子表。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections import Counter

import httpx

from . import config, db


def fetch_data(timeout: float = 60.0) -> dict:
    with httpx.Client(timeout=timeout, follow_redirects=True,
                      headers={"User-Agent": config.UA}) as http:
        resp = http.get(config.SAVEANNA_DATA_URL)
        resp.raise_for_status()
        return resp.json()


def filter_focus(data: dict) -> list[dict]:
    """只保留关注范围内的种子（默认 dead + critical，即站点的死种 + 濒危）。"""
    return [t for t in (data.get("torrents") or []) if t.get("danger") in config.FOCUS_DANGER]


def sync_saveanna(conn: sqlite3.Connection, data: dict | None = None) -> dict:
    data = fetch_data() if data is None else data
    rows = filter_focus(data)
    now = int(time.time())
    count = db.replace_torrents(conn, rows, now)
    db.meta_set(conn, {
        "last_saveanna_sync": now,
        "domains": json.dumps(data.get("domains") or [], ensure_ascii=False),
        "sources": json.dumps(data.get("sources") or [], ensure_ascii=False),
        "saveanna_stats": json.dumps(data.get("stats") or {}, ensure_ascii=False),
        "generated_at": data.get("generated_at") or "",
        "scrape_time": data.get("scrape_time") or "",
    })
    return {
        "count": count,
        "by_danger": dict(Counter(r["danger"] for r in rows)),
        "generated_at": data.get("generated_at"),
        "scrape_time": data.get("scrape_time"),
        "synced_at": now,
    }
