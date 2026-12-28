"""业务服务：115 任务同步、提交（新提交 + 失败重试，流式事件）。

同步/提交都持有进程级互斥锁，避免并发触发两次写操作。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from typing import Any, Iterator
from urllib.parse import quote, urlencode

from . import client115, config, db

_lock = threading.Lock()


class Busy(Exception):
    """已有同步或提交操作在进行。"""


@contextmanager
def exclusive():
    if not _lock.acquire(blocking=False):
        raise Busy("已有同步或提交操作正在进行，请等它完成后再试")
    try:
        yield
    finally:
        _lock.release()


def chunks(seq: list, n: int) -> Iterator[list]:
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def build_magnet(btih: str, name: str) -> str:
    """与 SaveAnna 站点生成的磁力链接格式一致：btih + dn + tracker 列表。"""
    params = [("dn", name)] + [("tr", t) for t in config.TRACKERS]
    return f"magnet:?xt=urn:btih:{btih.lower()}&{urlencode(params, quote_via=quote)}"


def is_incomplete(display_status: str | None, percent: Any) -> bool:
    """115 标记已完成但进度不足 100%（通常是合集里有文件没下全），视为可重新提交。"""
    return display_status == "finished" and float(percent or 0) < 100


# ---- 115 任务同步 ---------------------------------------------------------

# 进行中的状态：库里的进行中任务是同步时"必须找到"的目标
ACTIVE_STATUS = ("waiting", "downloading", "paused")
# 按状态拉取的三个列表：(名称, stat, 中文)；stat=12 下载中+等待中，9 失败+违规，11 成功
STATUS_LISTS = (("active", 12, "下载中"), ("failed", 9, "失败"), ("finished", 11, "成功"))


def sync_115(conn: sqlite3.Connection, client: client115.Client115, page_size: int,
             max_pages: int, auto: bool, full: bool = False,
             must_find: set[str] | None = None) -> dict:
    with exclusive():
        return _sync_115(conn, client, page_size, max_pages, auto, full, must_find)


def _sync_115(conn: sqlite3.Connection, client: client115.Client115, page_size: int,
              max_pages: int, auto: bool, full: bool = False,
              must_find: set[str] | None = None) -> dict:
    """拉取 115 任务，只保存 info_hash 命中种子表的任务（即 SaveAnna 磁力）。

    - 默认按状态拉取（stat=12 下载中 / 等待中，stat=9 失败 / 违规，stat=11 成功）：
      进行中和失败列表不长，全部拉完；成功列表很长（大半是用户的个人任务），拉到某一页没有
      SaveAnna 任务为止。这样每次都能拿到进行中 / 失败任务的全量最新状态，且不依赖列表顺序
      （115 的列表里重试过的任务会留在原位置）。库里的进行中任务和 ``must_find``（刚提交 / 重试的）
      是必须找到的目标：它们离开了下载中列表，就一定要在失败或成功列表里找到，否则继续往后翻。
    - ``full=True``：不分状态逐页拉取，某一页没有 SaveAnna 任务即停；完整覆盖时删除库里已不在 115 的任务。
    - ``auto`` 为真时忽略 max_pages（每个列表的页数上限改为 AUTO_MAX_PAGES）。
    """
    page_size = config.clamp(page_size, *config.PAGE_SIZE_RANGE)
    max_pages = config.clamp(max_pages, *config.MAX_PAGES_RANGE)
    cap = config.AUTO_MAX_PAGES if auto else max_pages
    hashes = db.focused_hashes(conn)
    now = int(time.time())

    known: dict[str, tuple[int, str]] = {}
    pending: set[str] = set()
    for h, add_time, status in conn.execute("SELECT info_hash, add_time, display_status FROM tasks"):
        known[h] = (int(add_time), status)
        if status in ACTIVE_STATUS:
            pending.add(h)
    pending |= {h for h in (must_find or ()) if h}

    info: dict = {"quota": None, "total": None, "count": None, "page_count": None}
    counts: dict[str, Any] = {}
    pages, fetched, kept, changed = 0, 0, 0, 0
    truncated, removed, stopped_by = False, 0, "done"

    def take(tasks: list) -> int:
        """入库本页的 SaveAnna 任务，返回条数；顺带统计变化、消掉已找到的目标。"""
        nonlocal kept, changed
        sa = [t for t in tasks if str(t.get("info_hash") or "").lower() in hashes]
        if sa:
            db.upsert_tasks(conn, sa, now)
        kept += len(sa)
        for t in sa:
            h = str(t.get("info_hash") or "").lower()
            k = known.get(h)
            changed += int(k is None or k != (int(t.get("add_time") or 0), str(t.get("display_status") or "")))
            pending.discard(h)
        return len(sa)

    lists: list[tuple[int | None, str | None]] = [(None, None)] if full else [(stat, name) for name, stat, _ in STATUS_LISTS]
    for stat, name in lists:
        page, done = 1, False
        while page <= cap:
            if pages:
                time.sleep(config.PAGE_DELAY)
            d = client.list_tasks(page, page_size, stat)
            tasks = d.get("tasks") or []
            for k in ("quota", "total"):  # 空页可能不带这些字段，不要用空值覆盖已取到的
                if d.get(k) is not None:
                    info[k] = d.get(k)
            if stat is None and tasks:  # 总数 / 总页数只在非空页上更新
                info["count"], info["page_count"] = d.get("count"), d.get("page_count")
            if name:
                counts[name] = d.get("count")
            pages, fetched = pages + 1, fetched + len(tasks)
            n_sa = take(tasks)
            page_count = int(d.get("page_count") or 0)
            if not tasks or (page_count and page >= page_count):
                if stopped_by == "done":
                    stopped_by = "end"
                done = True
                break
            if not n_sa and not pending and stat in (None, 11):
                stopped_by = "early"  # 全量 / 成功列表：这一页起没有 SaveAnna 任务了
                done = True
                break
            page += 1
        if not done:
            truncated = True

    # 只有全量且完整覆盖时才能断定"没拉到的任务已不在 115 上"
    if full and not truncated:
        removed = db.delete_tasks_not_synced(conn, now)
    hint = ""
    if truncated:
        hint = (f"已达{'自动模式' if auto else '最大页数'}上限 {cap} 页，仍有任务未拉完，"
                f"可调大页数或开启自动模式")
    elif pending:
        hint = (f"{len(pending)} 个进行中的任务未在任何状态列表里找到（可能已被暂停或删除），"
                f"可用「全量同步」核对")
    result = {
        "mode": "full" if full else "incremental",
        "pages_fetched": pages, "tasks_fetched": fetched, "tasks_kept": kept,
        "tasks_changed": changed, "tasks_removed": removed, "counts": counts,
        "pending_missing": len(pending), "stopped_by": stopped_by, "hint": hint,
        "auto": auto, "page_size": page_size, "max_pages": max_pages, **info, "synced_at": now,
    }
    db.meta_set(conn, {"last_115_sync": now, "115_meta": json.dumps(result, ensure_ascii=False)})
    return result


# ---- 账号与空间 ---------------------------------------------------------------

_account_cache: dict = {"data": None, "at": 0.0}
ACCOUNT_TTL = 300  # 秒；账号与空间变化慢，不必每次刷新页面都请求 115


def account_info(client: client115.Client115, refresh: bool = False) -> dict:
    """115 账号昵称 / uid / 头像 + 网盘空间（字节），带 5 分钟缓存。"""
    if not refresh and _account_cache["data"] and time.time() - _account_cache["at"] < ACCOUNT_TTL:
        return {**_account_cache["data"], "cached": True}
    user = client.user_info()
    storage = client.storage_info().get("1") or {}
    used = int(storage.get("size_used") or storage.get("used") or 0)
    total = int(storage.get("total") or 0)
    data = {
        "user_name": str(user.get("user_name") or ""),
        "user_id": str(user.get("user_id") or ""),
        "face": str(user.get("face") or ""),
        "vip": bool(user.get("vip")),
        "used": used, "total": total, "remain": max(0, total - used),
        "fetched_at": int(time.time()),
    }
    _account_cache.update(data=data, at=time.time())
    return {**data, "cached": False}


# ---- 提交 / 重试 ------------------------------------------------------------

def classify(conn: sqlite3.Connection, btih_list: list[str]) -> dict:
    """按库里的 115 状态把选中的种子分成：新提交 / 失败重试 / 跳过。"""
    rows: dict[str, sqlite3.Row] = {}
    ids = list(dict.fromkeys(b.strip().lower() for b in btih_list if b and b.strip()))
    for part in chunks(ids, 500):
        marks = ",".join("?" * len(part))
        for r in conn.execute(
            """SELECT t.btih, t.name, k.url, k.display_status, k.percent_done
               FROM torrents t LEFT JOIN tasks k ON k.info_hash = t.btih
               WHERE t.btih IN (%s)""" % marks, part):
            rows[r["btih"]] = r
    out: dict = {"new": [], "retry": [], "skipped": {}, "unknown": 0}
    for b in ids:
        r = rows.get(b)
        if r is None:
            out["unknown"] += 1
        elif r["display_status"] is None:
            out["new"].append((b, build_magnet(b, r["name"])))
        elif r["display_status"] == "failed" or is_incomplete(r["display_status"], r["percent_done"]):
            out["retry"].append((b, r["url"] or build_magnet(b, r["name"])))
        else:
            key = r["display_status"] or "other"
            out["skipped"][key] = out["skipped"].get(key, 0) + 1
    return out


def submit_stream(conn: sqlite3.Connection, client: client115.Client115, btih_list: list[str],
                  wp_path_id: str) -> Iterator[dict]:
    """提交选中的种子：未提交的直接添加；失败的先删再添加。以事件流形式产出进度。"""
    with exclusive():
        yield from _submit(conn, client, btih_list, wp_path_id)


def _submit(conn: sqlite3.Connection, client: client115.Client115, btih_list: list[str],
            wp_path_id: str) -> Iterator[dict]:
    wp_path_id = (wp_path_id or "").strip()
    c = classify(conn, btih_list)
    plans = [("retry", c["retry"]), ("submit", c["new"])]
    steps = sum(len(list(chunks(items, config.ADD_BATCH))) * (2 if kind == "retry" else 1)
                for kind, items in plans)
    total = len(c["new"]) + len(c["retry"])
    if total > config.SUBMIT_LIMIT:
        yield {"type": "error", "message": f"单次最多提交 {config.SUBMIT_LIMIT} 条，当前 {total} 条"}
        return
    yield {"type": "start", "new": len(c["new"]), "retry": len(c["retry"]),
           "skipped": c["skipped"], "unknown": c["unknown"], "wp_path_id": wp_path_id,
           "steps": steps}

    run_id = uuid.uuid4().hex[:12]
    summary = {"added": 0, "retried": 0, "delete_failed": 0, "add_failed": 0}
    errors: list[str] = []
    no = 0
    first_step = True
    ok_hashes: list[str] = []  # 添加成功的（前端据此从选中里移除）
    failed_hashes: list[str] = []  # 添加失败的（前端保留选中，便于重试）

    def outcome() -> dict:
        return {"ok": list(ok_hashes), "failed": list(failed_hashes)}

    def fail(step: str, kind: str, chunk: list, e: Exception):
        hashes = [h for h, _ in chunk]
        msg = str(getattr(e, "message", None) or e)
        logs = [(run_id, kind, step, h, 0, msg[:500], int(time.time())) for h in hashes]
        db.add_logs(conn, logs)
        errors.append(f"{kind}/{step}: {msg}")
        return {"type": "step", "no": no, "kind": kind, "step": step, "count": len(chunk),
                "ok": False, "message": msg}

    for kind, items in plans:
        for chunk in chunks(items, config.ADD_BATCH):
            if not first_step:
                time.sleep(config.BATCH_DELAY)
            first_step = False
            hashes = [h for h, _ in chunk]
            urls = [u for _, u in chunk]
            if kind == "retry":
                no += 1
                try:
                    sign, ts = client.get_sign()
                    client.delete_tasks(hashes, sign, ts)
                    db.add_logs(conn, [(run_id, kind, "delete", h, 1, "", int(time.time()))
                                       for h in hashes])
                    yield {"type": "step", "no": no, "kind": kind, "step": "delete",
                           "count": len(chunk), "ok": True, "message": ""}
                except (client115.ApiError115, client115.CookieError) as e:
                    summary["delete_failed"] += len(chunk)
                    yield fail("delete", kind, chunk, e)
                    if isinstance(e, (client115.LoginExpired, client115.CookieError)):
                        yield {"type": "error", "message": str(e), **outcome()}
                        return
            no += 1
            try:
                sign, ts = client.get_sign()
                resp = client.add_tasks(urls, wp_path_id, sign, ts)
                # 115 的添加接口整体 state 为真时仍可能逐条拒绝（result[i].state=false）
                rejected = [r for r in (resp.get("result") or []) if isinstance(r, dict) and not r.get("state", True)]
                stamp = int(time.time())
                n_ok = len(chunk)
                if rejected:
                    # result 条目带 info_hash / url，据此定位被拒的链接；定位不到则整批记为失败
                    bad = {str(r.get(k) or "").lower() for r in rejected for k in ("info_hash", "url")} - {""}
                    failed_idx = [i for i in range(len(chunk)) if not bad or hashes[i] in bad or urls[i].lower() in bad]
                    n_ok = len(chunk) - len(failed_idx)
                    msg = "；".join(str(r.get("error") or r.get("errtype") or r.get("errno") or "被拒绝") for r in rejected)[:500]
                    summary["add_failed"] += len(failed_idx)
                    db.add_logs(conn, [(run_id, kind, "add", hashes[i], 0, msg, stamp) for i in failed_idx]
                                + [(run_id, kind, "add", hashes[i], 1, "", stamp) for i in range(len(chunk)) if i not in failed_idx])
                    failed_hashes.extend(hashes[i] for i in failed_idx)
                    ok_hashes.extend(hashes[i] for i in range(len(chunk)) if i not in failed_idx)
                    yield {"type": "step", "no": no, "kind": kind, "step": "add",
                           "count": len(chunk), "ok": False,
                           "message": f"{len(failed_idx)}/{len(chunk)} 条被 115 拒绝：{msg}"}
                else:
                    db.add_logs(conn, [(run_id, kind, "add", h, 1, json.dumps(resp, ensure_ascii=False)[:300], stamp)
                                       for h in hashes])
                    ok_hashes.extend(hashes)
                    yield {"type": "step", "no": no, "kind": kind, "step": "add",
                           "count": len(chunk), "ok": True, "message": ""}
                summary["retried" if kind == "retry" else "added"] += n_ok
                if rejected and all("登录" in str(r.get("error") or "") for r in rejected):
                    yield {"type": "error", "message": "Cookie 可能已失效，请更新 cookie 文件", **outcome()}
                    return
            except (client115.ApiError115, client115.CookieError) as e:
                summary["add_failed"] += len(chunk)
                failed_hashes.extend(hashes)
                yield fail("add", kind, chunk, e)
                if isinstance(e, (client115.LoginExpired, client115.CookieError)):
                    yield {"type": "error", "message": str(e), **outcome()}
                    return

    # 提交后刷新：刚提交 / 重试的任务是必须找到的目标，重试的任务会留在列表深处的原位置
    targets = {h for h, _ in c["new"]} | {h for h, _ in c["retry"]}
    sync, sync_error = None, ""
    try:
        sync = _sync_115(conn, client, config.DEFAULT_PAGE_SIZE, 1, True, must_find=targets)
    except (client115.ApiError115, client115.CookieError) as e:
        sync_error = f"提交后刷新 115 状态失败：{e}"
    yield {"type": "done", "summary": summary, "errors": errors, "sync": sync,
           "sync_error": sync_error, "run_id": run_id, **outcome()}
