"""查询层：种子列表（筛选/分页/排序）、统计、导出、meta。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any

from . import config, db, services

# 115 状态分组：display_status → 分组；None 表示未提交；incomplete = 已完成但进度不足 100%
STATUS_LABEL = {
    "none": "未提交", "failed": "失败", "forbidden": "违规", "waiting": "等待中",
    "downloading": "下载中", "paused": "已暂停", "finished": "已完成", "incomplete": "不完整",
    "other": "其他",
}
STATUS_ORDER = ["none", "failed", "waiting", "downloading", "finished", "incomplete", "paused",
                "forbidden", "other"]
KNOWN_STATUS = ["failed", "forbidden", "waiting", "downloading", "paused", "finished"]
STATUS_FILTERS = {
    "none": "k.info_hash IS NULL",
    "failed": "k.display_status = 'failed'",
    "forbidden": "k.display_status = 'forbidden'",
    "waiting": "k.display_status = 'waiting'",
    "downloading": "k.display_status = 'downloading'",
    "paused": "k.display_status = 'paused'",
    "finished": "k.display_status = 'finished'",
    "incomplete": "k.display_status = 'finished' AND k.percent_done < 100",
    # SaveAnna 只允许认领 100% 完整保存的种子；115 有少量任务标记完成但 percentDone < 100
    "claimable": "k.display_status = 'finished' AND k.percent_done >= 100",
    "active": "k.display_status IN ('waiting', 'downloading', 'paused')",
    "other": "k.info_hash IS NOT NULL AND k.display_status NOT IN (%s)" % ",".join("?" * len(KNOWN_STATUS)),
}
# 行 / 统计共用的分组表达式
GROUP_SQL = ("CASE WHEN k.info_hash IS NULL THEN 'none' "
             "WHEN k.display_status = 'finished' AND k.percent_done < 100 THEN 'incomplete' "
             "ELSE k.display_status END")
# 死种优先于濒危，再做种数升序、大小降序；btih 作为稳定的末位排序键
DANGER_FIRST = "CASE t.danger WHEN 'dead' THEN 0 ELSE 1 END"
SORTS = {
    "default": f"{DANGER_FIRST}, t.seeders ASC, t.size_gb DESC, t.btih",
    "seeders": "t.seeders ASC, t.size_gb DESC, t.btih",
    "size": "t.size_gb DESC, t.btih",
    "name": "t.name COLLATE NOCASE ASC, t.btih",
    "status": "COALESCE(k.display_status, 'none') ASC, t.seeders ASC, t.btih",
    "add_time": "k.add_time DESC, t.btih",
}

SELECT_SQL = """
SELECT t.*, k.info_hash AS k_info_hash, k.name AS k_name, k.status AS k_status,
       k.display_status AS k_display_status, k.status_text AS k_status_text,
       k.percent_done AS k_percent_done, k.size AS k_size, k.url AS k_url,
       k.add_time AS k_add_time, k.last_update AS k_last_update, k.wp_path_id AS k_wp_path_id
FROM torrents t LEFT JOIN tasks k ON k.info_hash = t.btih
"""


@dataclass
class TorrentQuery:
    danger: str | None = None
    domains: list[str] = field(default_factory=list)
    source: str | None = None
    status: str | None = None
    unsaved: bool = False
    q: str | None = None
    sort: str = "default"
    page: int = 1
    page_size: int = 100

    def where(self) -> tuple[str, list]:
        clauses: list[str] = []
        params: list = []
        if self.danger:
            clauses.append("t.danger = ?")
            params.append(self.danger)
        if self.domains:
            marks = ",".join("?" * len(self.domains))
            clauses.append(f"EXISTS (SELECT 1 FROM json_each(t.domains) j WHERE j.value IN ({marks}))")
            params.extend(self.domains)
        if self.source:
            clauses.append("t.source = ?")
            params.append(self.source)
        if self.status in STATUS_FILTERS:
            clauses.append(STATUS_FILTERS[self.status])
            if self.status == "other":
                params.extend(KNOWN_STATUS)
        if self.unsaved:
            clauses.append("t.claimed = 0 AND t.submitted = 0")
        if self.q and self.q.strip():
            like = "%" + self.q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            clauses.append(r"(t.name LIKE ? ESCAPE '\' OR t.btih LIKE ? ESCAPE '\')")
            params.extend([like, like])
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def order(self) -> str:
        return SORTS.get(self.sort, SORTS["default"])

    def as_dict(self) -> dict:
        return {"danger": self.danger, "domains": self.domains, "source": self.source,
                "status": self.status, "unsaved": self.unsaved, "q": self.q, "sort": self.sort}


def row_to_item(row: sqlite3.Row) -> dict:
    has_task = row["k_info_hash"] is not None
    task = None
    if has_task:
        task = {
            "info_hash": row["k_info_hash"],
            "name": row["k_name"],
            "status": row["k_status"],
            "display_status": row["k_display_status"],
            "status_text": row["k_status_text"],
            "percentDone": row["k_percent_done"],
            "size": row["k_size"],
            "url": row["k_url"],
            "add_time": row["k_add_time"],
            "last_update": row["k_last_update"],
            "wp_path_id": row["k_wp_path_id"],
        }
    return {
        "btih": row["btih"],
        "name": row["name"],
        "danger": row["danger"],
        "danger_label": config.DANGER_LABEL.get(row["danger"], row["danger"]),
        "seeders": row["seeders"],
        "size_gb": row["size_gb"],
        "domains": json.loads(row["domains"] or "[]"),
        "source": row["source"],
        "claimed": bool(row["claimed"]),
        "submitted": bool(row["submitted"]),
        "claim_count": row["claim_count"],
        "submission_count": row["submission_count"],
        "magnet": services.build_magnet(row["btih"], row["name"]),
        "task": task,
        "status_group": status_group(row["k_display_status"], row["k_percent_done"], has_task),
    }


def status_group(display_status: str | None, percent: Any, has_task: bool) -> str:
    if not has_task:
        return "none"
    if services.is_incomplete(display_status, percent):
        return "incomplete"
    return display_status if display_status in KNOWN_STATUS else "other"


def list_torrents(conn: sqlite3.Connection, query: TorrentQuery) -> dict:
    where, params = query.where()
    total = conn.execute("SELECT COUNT(*) FROM torrents t LEFT JOIN tasks k ON k.info_hash = t.btih"
                         + where, params).fetchone()[0]
    query.page = max(1, query.page)
    query.page_size = config.clamp(query.page_size, 1, 1000)
    sql = SELECT_SQL + where + " ORDER BY " + query.order() + " LIMIT ? OFFSET ?"
    rows = conn.execute(sql, [*params, query.page_size, (query.page - 1) * query.page_size]).fetchall()
    return {"total": total, "page": query.page, "page_size": query.page_size,
            "pages": max(1, -(-total // query.page_size)),
            "items": [row_to_item(r) for r in rows]}


def torrent_ids(conn: sqlite3.Connection, query: TorrentQuery) -> list[str]:
    where, params = query.where()
    rows = conn.execute("SELECT t.btih FROM torrents t LEFT JOIN tasks k ON k.info_hash = t.btih"
                        + where + " ORDER BY " + query.order(), params)
    return [r[0] for r in rows]


def export_torrents(conn: sqlite3.Connection, query: TorrentQuery | None = None,
                    btih_list: list[str] | None = None) -> dict:
    if btih_list is not None:
        ids = list(dict.fromkeys(b.strip().lower() for b in btih_list if b.strip()))
        items = []
        for part in services.chunks(ids, 500):
            marks = ",".join("?" * len(part))
            rows = conn.execute(SELECT_SQL + " WHERE t.btih IN (%s) ORDER BY " % marks
                                + SORTS["default"], part).fetchall()
            items.extend(row_to_item(r) for r in rows)
        source = "selected"
        filters: dict = {"count": len(ids)}
    else:
        query = query or TorrentQuery()
        where, params = query.where()
        rows = conn.execute(SELECT_SQL + where + " ORDER BY " + query.order(), params).fetchall()
        items = [row_to_item(r) for r in rows]
        source = "filtered"
        filters = query.as_dict()
    return {"source": source, "count": len(items), "filters": filters, "items": items}


def stats(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(f"""
        SELECT t.danger, {GROUP_SQL} AS st, COUNT(*) AS n,
               SUM(CASE WHEN t.claimed = 0 AND t.submitted = 0 THEN 1 ELSE 0 END) AS unsaved,
               SUM(CASE WHEN k.display_status = 'finished' AND k.percent_done >= 100 THEN 1 ELSE 0 END) AS claimable
        FROM torrents t LEFT JOIN tasks k ON k.info_hash = t.btih
        GROUP BY t.danger, st""").fetchall()
    out: dict[str, Any] = {"total": 0, "unsaved": 0, "claimable": 0, "by_danger": {}, "by_status": {},
                           "by_danger_unsaved": {}}
    for r in rows:
        st = r["st"]
        group = st if (st in KNOWN_STATUS or st in ("none", "incomplete")) else "other"
        out["total"] += r["n"]
        out["unsaved"] += r["unsaved"] or 0
        out["claimable"] += r["claimable"] or 0
        out["by_danger"][r["danger"]] = out["by_danger"].get(r["danger"], 0) + r["n"]
        out["by_danger_unsaved"][r["danger"]] = out["by_danger_unsaved"].get(r["danger"], 0) + (r["unsaved"] or 0)
        out["by_status"][group] = out["by_status"].get(group, 0) + r["n"]
    out["status_order"] = STATUS_ORDER
    return out


def meta(conn: sqlite3.Connection) -> dict:
    return {
        "torrents_count": db.torrents_count(conn),
        "tasks_count": db.tasks_count(conn),
        "domains": db.meta_get_json(conn, "domains", []),
        "sources": db.meta_get_json(conn, "sources", []),
        "danger_labels": config.DANGER_LABEL,
        "focus_danger": list(config.FOCUS_DANGER),
        "status_labels": STATUS_LABEL,
        "status_order": STATUS_ORDER,
        "saveanna": {
            "last_sync": int(db.meta_get(conn, "last_saveanna_sync", 0) or 0),
            "generated_at": db.meta_get(conn, "generated_at", ""),
            "scrape_time": db.meta_get(conn, "scrape_time", ""),
            "stats": db.meta_get_json(conn, "saveanna_stats", {}),
        },
        "115": db.meta_get_json(conn, "115_meta", {}),
        "save_dir": {
            "configured": bool(config.WP_PATH_ID),
            "wp_path_id": config.WP_PATH_ID,
        },
        "cookie_file": {"exists": config.COOKIE_FILE.exists(), "name": config.COOKIE_FILE.name},
        "limits": {
            "add_batch": config.ADD_BATCH, "submit_limit": config.SUBMIT_LIMIT,
            "claim_batch": config.CLAIM_BATCH,
            "page_size_range": list(config.PAGE_SIZE_RANGE),
            "max_pages_range": list(config.MAX_PAGES_RANGE),
            "auto_max_pages": config.AUTO_MAX_PAGES,
        },
        "defaults": {
            "page_size": config.DEFAULT_PAGE_SIZE, "max_pages": config.DEFAULT_MAX_PAGES,
            "auto": True,
        },
    }
