"""业务服务：115 任务同步、提交（新提交 + 失败重试，流式事件）、链接分享。

同步 / 提交 / 分享都持有进程级互斥锁，避免并发触发两次写操作。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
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


# ---- 链接分享 ---------------------------------------------------------------

# 115 的分享状态：0 处理中（新建后先审核）、1 正常；其余（4 已取消、6 违规、7 已过期）视为已失效
SHARE_ACTIVE_STATES = (0, 1)
EXCLUDED_LABEL = {
    "shared": "已分享", "active": "下载中", "incomplete": "不完整",
    "not_saveanna": "非 SaveAnna 下载", "unknown": "不在任务列表",
}


@dataclass
class ShareTarget:
    """一个可分享的种子：下载结果（115 文件 / 目录 id）及其任务信息。"""
    btih: str
    name: str
    fid: str
    add_time: int
    size: int


class ShareConfigError(Exception):
    """分享已创建，但改成长期 / 设置提取码失败。"""

    def __init__(self, record: dict, message: str):
        super().__init__(message)
        self.record = record
        self.message = message


def share_link(url: str, receive_code: str) -> str:
    """带提取码的完整链接（115 会自动填充提取码）。"""
    return f"{url}?password={receive_code}" if receive_code else url


def _task_fid(task: dict) -> str:
    """任务下载结果的 115 文件 / 目录 id。"""
    return str(task.get("delete_file_id") or task.get("file_id") or "")


def _public_share(record: dict) -> dict:
    """事件流里给前端的分享信息。"""
    code, url = record["share_code"], record["share_url"]
    return {"share_code": code, "url": url, "link": share_link(url, record["receive_code"]),
            "receive_code": record["receive_code"], "state_text": record["share_state_text"]}


def scan_share_dir(conn: sqlite3.Connection, client: client115.Client115, wp_path_id: str) -> Iterator[dict]:
    """找出分享目录里可以分享的种子。只读 115（顺带把拉到的 SaveAnna 任务状态入库）。

    产出进度事件，用 return 返回结果。可分享 = info_hash 在种子库 ∧ 115 已完成且进度 100% ∧ 下载结果在
    分享目录里 ∧ 当前没有有效的分享（已失效的可以重新分享）。目录里其它条目按原因计入 excluded；
    已完成 100% 但下载结果不在目录里的 SaveAnna 种子计入 elsewhere。
    """
    hashes = db.focused_hashes(conn)
    now = int(time.time())

    def progress(msg: str) -> dict:
        return {"type": "progress", "message": msg}

    yield progress(f"列出分享目录 {wp_path_id} …")
    entries: dict[str, str] = {}
    offset = 0
    while True:
        d = client.list_entries(wp_path_id, offset, 1150)
        entries.update((it["cid"], it["name"]) for it in d["items"])
        offset += len(d["items"])
        if not d["items"] or offset >= d["count"]:
            break
    yield progress(f"分享目录共 {len(entries)} 项，拉取 115 任务列表…")

    sa_by_fid: dict[str, dict] = {}  # SaveAnna 任务的下载结果 id → 任务
    any_fid: set[str] = set()        # 所有任务（含个人下载）的下载结果 id
    pages = 0
    for stat, label in ((12, "下载中"), (11, "成功")):
        page, page_count = 1, 0
        while True:
            if pages:
                time.sleep(config.PAGE_DELAY)
            d = client.list_tasks(page, config.DEFAULT_PAGE_SIZE, stat)
            rows = d.get("tasks") or []
            pages += 1
            any_fid.update(fid for fid in map(_task_fid, rows) if fid)
            sa = [t for t in rows if str(t.get("info_hash") or "").lower() in hashes]
            db.upsert_tasks(conn, sa, now)
            sa_by_fid.update((_task_fid(t), t) for t in sa if _task_fid(t))
            page_count = int(d.get("page_count") or 0)
            yield progress(f"115「{label}」列表 {page}/{page_count or '?'} 页")
            if not rows or (page_count and page >= page_count):
                break
            page += 1

    shared = {r[0] for r in conn.execute(
        "SELECT si.btih FROM share_items si JOIN shares s ON s.share_code = si.share_code "
        "WHERE s.share_state IN (?, ?)", SHARE_ACTIVE_STATES)}
    candidates: list[ShareTarget] = []
    excluded: dict[str, int] = dict.fromkeys(EXCLUDED_LABEL, 0)
    elsewhere = 0
    for fid, t in sa_by_fid.items():
        finished = t.get("display_status") == "finished"
        pct = float(t.get("percentDone") or 0)
        if fid not in entries:
            elsewhere += int(finished and pct >= 100)
            continue
        if not finished or pct < 100:
            excluded["incomplete" if finished else "active"] += 1
        elif str(t.get("info_hash") or "").lower() in shared:
            excluded["shared"] += 1
        else:
            # 用 115 上实际的文件夹名（115 可能给重名项自动改名），与分享里看到的一致
            candidates.append(ShareTarget(str(t.get("info_hash") or "").lower(), entries[fid], fid,
                                          int(t.get("add_time") or 0), int(t.get("size") or 0)))
    for cid in entries:
        if cid not in sa_by_fid:
            # 在 115 任务列表里但不是 SaveAnna 的磁力；或任务已删除 / 不是离线下载
            excluded["not_saveanna" if cid in any_fid else "unknown"] += 1
    # 按添加时间先后分批：先下载的先分享
    candidates.sort(key=lambda c: (c.add_time, c.btih))
    return {"wp_path_id": wp_path_id, "dir_count": len(entries), "candidates": candidates,
            "excluded": excluded, "elsewhere": elsewhere, "pages": pages}


def _run_scan(conn: sqlite3.Connection, client: client115.Client115, wp_path_id: str) -> dict:
    gen = scan_share_dir(conn, client, wp_path_id)
    while True:
        try:
            next(gen)
        except StopIteration as e:
            return e.value


def share_preview(conn: sqlite3.Connection, client: client115.Client115, wp_path_id: str,
                  per_share: int = config.SHARE_BATCH) -> dict:
    """预演：将创建多少个分享、每个多少个种子，以及目录里被排除的条目。不写 115。"""
    per_share = config.clamp(int(per_share or config.SHARE_BATCH), *config.SHARE_BATCH_RANGE)
    plan = _run_scan(conn, client, wp_path_id)
    targets = plan["candidates"]
    return {"wp_path_id": wp_path_id, "dir_count": plan["dir_count"], "total": len(targets),
            "per_share": per_share, "batches": [len(c) for c in chunks(targets, per_share)],
            "excluded": plan["excluded"], "elsewhere": plan["elsewhere"], "pages": plan["pages"]}


def _one_share(conn: sqlite3.Connection, client: client115.Client115, items: list[ShareTarget],
               receive_code: str, wp_path_id: str) -> dict:
    """创建一个分享并入库：share/send → updateshare（长期 + 提取码）→ shareinfo 回读实际状态。"""
    now = int(time.time())
    sent = client.share_send([it.fid for it in items])
    code = str(sent.get("share_code") or "")
    record = {**client115.share_fields(sent), "share_code": code, "wp_path_id": wp_path_id,
              "created_at": now, "count": len(items)}
    record["share_url"] = record["share_url"] or f"https://115cdn.com/s/{code}"
    rows = [{"btih": it.btih, "share_code": code, "cid": it.fid, "name": it.name} for it in items]
    try:
        client.share_update(code, receive_code)
        record.update(client.share_info(code))  # 状态、提取码、有效期以 115 回读的为准
    except (client115.ApiError115, client115.CookieError) as e:
        if isinstance(e, (client115.LoginExpired, client115.CookieError)):
            raise
        # 分享已经建成，只是没改成想要的配置：照样入库，由调用方中止并提示去 115 网页里调整
        db.upsert_shares(conn, [record], checked_at=now)
        db.upsert_share_items(conn, rows, now)
        raise ShareConfigError(record, f"分享 {code} 已创建，但设置为长期 / 提取码失败：{e}") from e
    db.upsert_shares(conn, [record], checked_at=now)
    db.upsert_share_items(conn, rows, now)
    return record


def _share_batch(conn: sqlite3.Connection, client: client115.Client115, items: list[ShareTarget],
                 receive_code: str, wp_path_id: str, results: dict) -> None:
    """为一个批次的种子创建分享，结果写进 results（shares / failed / errors / failures）。

    整批被 115 拒绝时对半拆分后重试：文件数超过上限的批次会被拆小，个别有问题的种子会被隔离成
    单个失败而不影响其余。登录失效，或失败次数超过 SHARE_MAX_ERRORS（次数上限、系统错误 ...）时中止。
    """
    try:
        results["shares"].append(_one_share(conn, client, items, receive_code, wp_path_id))
    except (client115.ApiError115, client115.CookieError) as e:
        if isinstance(e, (client115.LoginExpired, client115.CookieError)):
            raise
        msg = str(getattr(e, "message", None) or e)
        results["failures"] += 1
        if results["failures"] > config.SHARE_MAX_ERRORS:
            raise client115.ApiError115(e.action, f"创建分享已失败 {results['failures']} 次，已中止（最后一次：{msg}）") from e
        if len(items) == 1:
            results["failed"].extend(items)
            results["errors"].append(f"{items[0].name[:60]}：{msg}")
            return
        half = len(items) // 2
        _share_batch(conn, client, items[:half], receive_code, wp_path_id, results)
        _share_batch(conn, client, items[half:], receive_code, wp_path_id, results)


def share_stream(conn: sqlite3.Connection, client: client115.Client115, wp_path_id: str,
                 receive_code: str = "", per_share: int = config.SHARE_BATCH) -> Iterator[dict]:
    """为分享目录里可分享的种子分批创建 115 分享链接，以事件流形式产出进度。"""
    with exclusive():
        yield from _share(conn, client, wp_path_id, receive_code, per_share)


def _share(conn: sqlite3.Connection, client: client115.Client115, wp_path_id: str,
           receive_code: str, per_share: int) -> Iterator[dict]:
    receive_code = (receive_code or "").strip()
    per_share = config.clamp(int(per_share or config.SHARE_BATCH), *config.SHARE_BATCH_RANGE)
    plan = yield from scan_share_dir(conn, client, wp_path_id)
    targets = plan["candidates"]
    batches = list(chunks(targets, per_share))
    yield {"type": "start", "total": len(targets), "shares": len(batches), "per_share": per_share,
           "dir_count": plan["dir_count"], "excluded": plan["excluded"], "elsewhere": plan["elsewhere"]}

    results: dict[str, list] = {"shares": [], "failed": [], "errors": [], "failures": 0}

    def done() -> dict:
        created = results["shares"]
        return {"type": "done",
                "summary": {"created": len(created), "shared": sum(s["count"] for s in created),
                            "failed": len(results["failed"])},
                "errors": list(results["errors"]), "shares": [{**_public_share(s), "count": s["count"]}
                                                              for s in created]}

    if not batches:
        yield done()
        return
    for no, batch in enumerate(batches, 1):
        if no > 1:
            time.sleep(config.BATCH_DELAY)
        yield {"type": "progress", "message": f"创建第 {no}/{len(batches)} 个分享（{len(batch)} 个种子）…"}
        first = len(results["shares"])
        try:
            _share_batch(conn, client, batch, receive_code, wp_path_id, results)
        except ShareConfigError as e:
            yield {"type": "step", "no": no, "count": e.record["count"], "ok": False,
                   "message": e.message, **_public_share(e.record)}
            yield {**done(), "type": "error", "message": e.message}
            return
        except (client115.ApiError115, client115.CookieError) as e:
            yield {"type": "step", "no": no, "count": len(batch), "ok": False, "message": str(e)}
            yield {**done(), "type": "error", "message": f"第 {no} 个分享创建失败，已中止：{e}"}
            return
        # 一个批次可能被拆成多个分享；进度按已分享的种子数推进
        for s in results["shares"][first:]:
            yield {"type": "step", "count": s["count"], "ok": True, "message": "", **_public_share(s)}
    yield done()


def refresh_shares(conn: sqlite3.Connection, client: client115.Client115) -> dict:
    """用 115 的分享列表刷新本工具创建的分享的状态（处理中 → 正常 / 违规 / 已取消 ...）。只读 115。"""
    known = {r[0] for r in conn.execute("SELECT share_code FROM shares")}
    if not known:
        return {"total": 0, "updated": 0, "missing": 0}
    now, seen, offset, total = int(time.time()), set(), 0, 0
    while True:
        d = client.share_list(offset)
        updates = [it for it in d["items"] if it["share_code"] in known]
        seen.update(it["share_code"] for it in updates)
        if updates:
            db.upsert_shares(conn, updates, checked_at=now)
        total, offset = d["count"], offset + len(d["items"])
        if not d["items"] or offset >= total or offset >= config.SHARE_LIST_MAX:
            break
    return {"total": total, "updated": len(seen), "missing": len(known - seen)}
