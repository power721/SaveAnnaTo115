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
    # 只有「所在分享正常且不含对匿名访客隐藏的文件」的种子才可认领：115 会把违规文件对分享的匿名访客
    # 隐藏（本人登录看是完整的），光看 115 标记完成不够，别人未必能下全。标记用「刷新状态」从 115 读取
    "claimable": ("k.display_status = 'finished' AND k.percent_done >= 100 AND s.share_state = 1 AND s.have_vio = 0"),
    "active": "k.display_status IN ('waiting', 'downloading', 'paused')",
    "other": "k.info_hash IS NOT NULL AND k.display_status NOT IN (%s)" % ",".join("?" * len(KNOWN_STATUS)),
}
# 行 / 统计共用的分组表达式
GROUP_SQL = ("CASE WHEN k.info_hash IS NULL THEN 'none' "
             "WHEN k.display_status = 'finished' AND k.percent_done < 100 THEN 'incomplete' "
             "ELSE k.display_status END")
# 分享状态分组：未分享 / 已分享（含处理中）/ 已失效（取消、违规、过期）；vio 是附加筛选（分享含对匿名访客隐藏的文件）
SHARE_LABEL = {"unshared": "未分享", "shared": "已分享", "invalid": "分享已失效", "vio": "分享含隐藏文件"}
SHARE_ORDER = ["unshared", "shared", "invalid"]
SHARE_FILTERS = {
    "unshared": "si.btih IS NULL",
    "shared": "si.btih IS NOT NULL AND s.share_state IN (0, 1)",
    "invalid": "si.btih IS NOT NULL AND s.share_state NOT IN (0, 1)",
    "vio": "si.btih IS NOT NULL AND s.have_vio = 1",
}
SHARE_GROUP_SQL = ("CASE WHEN si.btih IS NULL THEN 'unshared' "
                   "WHEN s.share_state IN (0, 1) THEN 'shared' ELSE 'invalid' END")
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

# 种子 + 115 任务 + 当前所属分享；筛选 / 统计 / 导出共用
JOIN_SQL = """
FROM torrents t LEFT JOIN tasks k ON k.info_hash = t.btih
LEFT JOIN share_items si ON si.btih = t.btih LEFT JOIN shares s ON s.share_code = si.share_code
"""
SELECT_SQL = """
SELECT t.*, k.info_hash AS k_info_hash, k.name AS k_name, k.status AS k_status,
       k.display_status AS k_display_status, k.status_text AS k_status_text,
       k.percent_done AS k_percent_done, k.size AS k_size, k.url AS k_url,
       k.add_time AS k_add_time, k.last_update AS k_last_update, k.wp_path_id AS k_wp_path_id,
       k.file_id AS k_file_id,
       s.share_code AS s_share_code, s.share_url AS s_share_url, s.receive_code AS s_receive_code,
       s.share_state AS s_share_state, s.share_state_text AS s_share_state_text, si.shared_at AS s_shared_at,
       s.have_vio AS s_have_vio, s.claimed AS s_claimed
""" + JOIN_SQL


@dataclass
class TorrentQuery:
    danger: str | None = None
    domains: list[str] = field(default_factory=list)
    source: str | None = None
    status: str | None = None
    unsaved: bool = False
    share: str | None = None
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
        if self.share in SHARE_FILTERS:
            clauses.append(SHARE_FILTERS[self.share])
        if self.q and self.q.strip():
            like = "%" + self.q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            clauses.append(r"(t.name LIKE ? ESCAPE '\' OR t.btih LIKE ? ESCAPE '\')")
            params.extend([like, like])
        return (" WHERE " + " AND ".join(clauses)) if clauses else "", params

    def order(self) -> str:
        return SORTS.get(self.sort, SORTS["default"])

    def as_dict(self) -> dict:
        return {"danger": self.danger, "domains": self.domains, "source": self.source,
                "status": self.status, "unsaved": self.unsaved, "share": self.share, "q": self.q,
                "sort": self.sort}


def share_group(state: int | None, has_share: bool) -> str:
    """种子的分享状态分组：unshared / shared / invalid。"""
    if not has_share:
        return "unshared"
    return "shared" if state in services.SHARE_ACTIVE_STATES else "invalid"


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
            "file_id": row["k_file_id"] or "",  # 下载结果的 115 文件 / 目录 id，单独分享时用
        }
    code, url = row["s_share_code"], row["s_share_url"] or ""
    share = None
    if code:
        state = int(row["s_share_state"] or 0)
        have_vio = int(row["s_have_vio"] if row["s_have_vio"] is not None else -1)
        share = {
            "share_code": code, "url": url, "receive_code": row["s_receive_code"] or "",
            "link": services.share_link(url, row["s_receive_code"] or ""),
            "state": state, "state_text": row["s_share_state_text"] or "",
            "shared_at": row["s_shared_at"],
            "have_vio": have_vio,  # 1 = 含对匿名访客隐藏的文件（不能认领）；0 = 不含；-1 = 还没刷新过
            "claim_ok": state == 1 and have_vio == 0,
            "claimed": bool(row["s_claimed"]),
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
        "share": share,
        "share_group": share_group(row["s_share_state"], bool(code)),
    }


def status_group(display_status: str | None, percent: Any, has_task: bool) -> str:
    if not has_task:
        return "none"
    if services.is_incomplete(display_status, percent):
        return "incomplete"
    return display_status if display_status in KNOWN_STATUS else "other"


def list_torrents(conn: sqlite3.Connection, query: TorrentQuery) -> dict:
    where, params = query.where()
    total = conn.execute("SELECT COUNT(*) " + JOIN_SQL + where, params).fetchone()[0]
    query.page = max(1, query.page)
    query.page_size = config.clamp(query.page_size, 1, 1000)
    sql = SELECT_SQL + where + " ORDER BY " + query.order() + " LIMIT ? OFFSET ?"
    rows = conn.execute(sql, [*params, query.page_size, (query.page - 1) * query.page_size]).fetchall()
    return {"total": total, "page": query.page, "page_size": query.page_size,
            "pages": max(1, -(-total // query.page_size)),
            "items": [row_to_item(r) for r in rows]}


def torrent_ids(conn: sqlite3.Connection, query: TorrentQuery) -> list[str]:
    where, params = query.where()
    rows = conn.execute("SELECT t.btih " + JOIN_SQL + where + " ORDER BY " + query.order(), params)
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
        SELECT t.danger, {GROUP_SQL} AS st, {SHARE_GROUP_SQL} AS sh, COUNT(*) AS n,
               SUM(CASE WHEN t.claimed = 0 AND t.submitted = 0 THEN 1 ELSE 0 END) AS unsaved,
               SUM(CASE WHEN {STATUS_FILTERS["claimable"]} THEN 1 ELSE 0 END) AS claimable,
               SUM(CASE WHEN k.display_status = 'finished' AND k.percent_done >= 100 AND s.share_state IN (0, 1)
                             AND s.have_vio = 1 THEN 1 ELSE 0 END) AS share_vio
        {JOIN_SQL}
        GROUP BY t.danger, st, sh""").fetchall()
    out: dict[str, Any] = {"total": 0, "unsaved": 0, "claimable": 0, "share_vio": 0, "by_danger": {}, "by_status": {},
                           "by_danger_unsaved": {}, "by_share": dict.fromkeys(SHARE_ORDER, 0)}
    for r in rows:
        st = r["st"]
        group = st if (st in KNOWN_STATUS or st in ("none", "incomplete")) else "other"
        out["total"] += r["n"]
        out["unsaved"] += r["unsaved"] or 0
        out["claimable"] += r["claimable"] or 0
        out["share_vio"] += r["share_vio"] or 0
        out["by_danger"][r["danger"]] = out["by_danger"].get(r["danger"], 0) + r["n"]
        out["by_danger_unsaved"][r["danger"]] = out["by_danger_unsaved"].get(r["danger"], 0) + (r["unsaved"] or 0)
        out["by_status"][group] = out["by_status"].get(group, 0) + r["n"]
        out["by_share"][r["sh"]] += r["n"]
    out["status_order"] = STATUS_ORDER
    out["share_order"] = SHARE_ORDER
    return out


def list_shares(conn: sqlite3.Connection) -> dict:
    """本工具创建的全部分享（新的在前），带每个分享里的种子数和「含隐藏文件」标记。"""
    rows = conn.execute("""
        SELECT s.*, COUNT(si.btih) AS torrent_count
        FROM shares s LEFT JOIN share_items si ON si.share_code = s.share_code
        GROUP BY s.share_code ORDER BY s.created_at DESC, s.share_code""").fetchall()
    items = []
    for r in rows:
        it = dict(r)
        it["share_state"] = int(it["share_state"] or 0)
        it["have_vio"] = int(it["have_vio"] if it["have_vio"] is not None else -1)
        it["claimed"] = bool(it["claimed"])
        it["active"] = it["share_state"] in services.SHARE_ACTIVE_STATES
        it["share_group"] = share_group(it["share_state"], True)
        # 可以认领 / 可以提交给 SaveAnna：分享已处理完（正常）且不含对匿名访客隐藏的文件
        it["claim_ok"] = it["share_state"] == 1 and it["have_vio"] == 0
        it["link"] = services.share_link(it["share_url"], it["receive_code"])
        items.append(it)
    return {"count": len(items), "items": items, "labels": SHARE_LABEL}


def share_torrents(conn: sqlite3.Connection, share_code: str) -> dict:
    """某个分享里的种子（btih 列表，附带种子库里的名称）。"""
    share = conn.execute("SELECT share_code, share_url, receive_code, share_state, share_state_text "
                         "FROM shares WHERE share_code = ?", (share_code,)).fetchone()
    if share is None:
        return {"share_code": share_code, "count": 0, "items": []}
    rows = conn.execute("""
        SELECT si.btih, si.cid, si.name AS dl_name, si.shared_at, t.name, t.size_gb
        FROM share_items si LEFT JOIN torrents t ON t.btih = si.btih
        WHERE si.share_code = ? ORDER BY si.shared_at, t.name, si.btih""", (share_code,)).fetchall()
    items = [{"btih": r["btih"], "cid": r["cid"], "name": r["name"] or r["dl_name"], "size_gb": r["size_gb"],
              "shared_at": r["shared_at"]} for r in rows]
    return {"share_code": share_code, "url": share["share_url"], "receive_code": share["receive_code"],
            "state": int(share["share_state"] or 0), "state_text": share["share_state_text"],
            "link": services.share_link(share["share_url"], share["receive_code"]),
            "count": len(items), "items": items}


def share_text(conn: sqlite3.Connection, share_code: str | None = None) -> str:
    """给 SaveAnna「批量上传」用的提交文本：每个分享一段（链接、提取码、包含的种子清单）。

    只输出状态正常、不含对匿名访客隐藏的文件的分享（和可认领的条件一致），别人才能下全。
    清单每行 ``info_hash  种子名``（种子名即 115 离线任务的名称，通常就是下载下来的文件夹名）。
    ``share_code`` 为空时输出全部，按创建先后排列。
    """
    sql = "SELECT share_code, share_url, receive_code FROM shares WHERE share_state = 1 AND have_vio = 0"
    params: list = []
    if share_code is not None:
        sql += " AND share_code = ?"
        params.append(share_code)
    shares = conn.execute(sql + " ORDER BY created_at, share_code", params).fetchall()
    items: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute("""
            SELECT si.share_code, si.btih, si.name FROM share_items si
            JOIN shares s ON s.share_code = si.share_code WHERE s.share_state = 1 AND s.have_vio = 0
            ORDER BY si.shared_at, si.name, si.btih"""):
        items.setdefault(r["share_code"], []).append(r)
    blocks = []
    for no, s in enumerate(shares, 1):
        code = s["receive_code"]
        rows = items.get(s["share_code"], [])
        lines = [f"分享 {no}", f"链接：{services.share_link(s['share_url'], code)}",
                 f"提取码：{code or '无'}", f"包含 {len(rows)} 个种子（info_hash  种子名）："]
        lines += [f"{r['btih']}  {r['name']}" for r in rows]
        blocks.append("\n".join(lines))
    total = sum(len(items.get(s["share_code"], [])) for s in shares)
    return (f"总计：{total} 个种子\n\n" + "\n\n".join(blocks) + "\n") if blocks else ""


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
        "share_labels": SHARE_LABEL,
        "share_order": SHARE_ORDER,
        "excluded_labels": services.EXCLUDED_LABEL,
        "single_labels": services.SINGLE_EXCLUDED_LABEL,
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
            "share_batch": config.SHARE_BATCH, "share_batch_range": list(config.SHARE_BATCH_RANGE),
            "page_size_range": list(config.PAGE_SIZE_RANGE),
            "max_pages_range": list(config.MAX_PAGES_RANGE),
            "auto_max_pages": config.AUTO_MAX_PAGES,
        },
        "defaults": {
            "page_size": config.DEFAULT_PAGE_SIZE, "max_pages": config.DEFAULT_MAX_PAGES,
            "auto": True, "share_code": config.SHARE_CODE,
        },
    }
