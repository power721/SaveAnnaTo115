"""业务服务：115 任务同步、提交（新提交 + 失败重试，流式事件）、链接分享（分批 + 单个）。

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
from typing import Any, Iterable, Iterator
from urllib.parse import quote, urlencode

import httpx

from . import client115, config, db

_lock = threading.Lock()


class Busy(Exception):
    """已有同步、提交或分享操作在进行。"""


@contextmanager
def exclusive():
    if not _lock.acquire(blocking=False):
        raise Busy("已有同步、提交或分享操作正在进行，请等它完成后再试")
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


def _offline_quota(client: client115.Client115) -> int | None:
    """读取 115 当前离线配额。配额读取失败不阻止提交。"""
    try:
        value = client.list_tasks(1, config.DEFAULT_PAGE_SIZE, stat=12).get("quota")
        return int(value) if value is not None else None
    except (client115.ApiError115, client115.CookieError, httpx.HTTPError, TypeError, ValueError):
        return None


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
    quota_before = _offline_quota(client) if total else None
    yield {"type": "start", "new": len(c["new"]), "retry": len(c["retry"]),
           "skipped": c["skipped"], "unknown": c["unknown"], "wp_path_id": wp_path_id,
           "steps": steps, "quota_before": quota_before}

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
    quota_after = None
    if sync is not None and sync.get("quota") is not None:
        try:
            quota_after = int(sync["quota"])
        except (TypeError, ValueError):
            pass
    quota_successful = None
    if quota_before is not None and quota_after is not None:
        quota_successful = min(total, max(0, quota_before - quota_after))
    yield {"type": "done", "summary": summary, "errors": errors, "sync": sync,
           "sync_error": sync_error, "run_id": run_id, "quota_before": quota_before,
           "quota_after": quota_after, "quota_successful": quota_successful, **outcome()}


# ---- 链接分享 ---------------------------------------------------------------

# 115 的分享状态：0 处理中（新建后先审核）、1 正常；其余（4 已取消、6 违规、7 已过期）视为已失效
SHARE_ACTIVE_STATES = (0, 1)
ACTIVE_DISPLAY = ("waiting", "downloading", "paused")
EXCLUDED_LABEL = {"shared": "已分享", "active": "下载中", "incomplete": "不完整"}


@dataclass
class ShareTarget:
    """一个可分享的种子：离线任务的下载结果（115 文件 / 目录 id）及任务信息。"""
    btih: str
    name: str
    fid: str
    add_time: int
    size: int
    wp_path_id: str = ""  # 任务保存到的目录：115 要求一个分享里的条目在同一目录，据此分组


class ShareConfigError(Exception):
    """分享已创建，但改成长期 / 设置提取码失败。"""

    def __init__(self, record: dict, message: str):
        super().__init__(message)
        self.record = record
        self.message = message


RESTRICTED_TEXT = "115 已限制此账号的分享"


def _restricted_abort(unit: str, left: int) -> str:
    """账号被限制分享（client115.ShareRestricted）时的中止提示：账号级的，之后每次都会被拒，
    剩下的不再尝试。left = 没处理的个数。"""
    rest = f"，其余 {left} {unit}未处理" if left > 0 else ""
    return f"{RESTRICTED_TEXT}，已中止{rest}；请稍后再试，仍不行就联系 115 客服"


class ShareQuotaExhausted(Exception):
    """今天的分享额度（SHARE_DAILY_LIMIT）用完了，在发 share/send 之前拦下。"""


def shares_today(conn: sqlite3.Connection, now: float | None = None) -> int:
    """本工具今天（本地日期 0 点起）建了多少个分享：shares 表每行是一个建成的分享。"""
    t = time.localtime(now if now is not None else time.time())
    start = int(time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1)))
    return conn.execute("SELECT COUNT(*) FROM shares WHERE created_at >= ?", (start,)).fetchone()[0]


def share_quota(conn: sqlite3.Connection, now: float | None = None) -> dict:
    """今天的分享额度：limit 每天上限 / used 已建 / left 还能建。"""
    used = shares_today(conn, now)
    return {"limit": config.SHARE_DAILY_LIMIT, "used": used, "left": max(0, config.SHARE_DAILY_LIMIT - used)}


def _quota_notice(left: int) -> str:
    """额度用完、就此停下的提示。left = 没处理的种子数。"""
    return (f"今天建的分享已到上限（每天 {config.SHARE_DAILY_LIMIT} 个），已停止，其余 {left} 个种子未处理；"
            f"明天再继续")


_last_share_send = 0.0  # 上一次 share/send 的时刻（monotonic）


def _share_wait() -> float:
    """离下一次 share/send 还要等几秒：两次之间至少隔 SHARE_DELAY 秒。"""
    return max(0.0, config.SHARE_DELAY - (time.monotonic() - _last_share_send))


def _pace_share_send() -> None:
    """每次 share/send 之前调用：等够间隔再发（整批被拒后拆分重试的几次也算）。"""
    global _last_share_send
    wait = _share_wait()
    if wait:
        time.sleep(wait)
    _last_share_send = time.monotonic()


def _wait_suffix() -> str:
    """进度行里标出还要等多久才创建（不用等就不标）。"""
    wait = _share_wait()
    return f"（{wait:g} 秒后创建）" if wait >= 1 else ""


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


def scan_share_tasks(conn: sqlite3.Connection, client: client115.Client115) -> Iterator[dict]:
    """从 115 离线任务里找出可以分享的种子。只读 115（顺带把拉到的 SaveAnna 任务状态入库）。

    产出进度事件，用 return 返回结果。可分享 = info_hash 在种子库 ∧ 115 已完成且进度 100% ∧ 有下载结果 id ∧
    当前没有有效的分享（已失效的可以重新分享）。分享的是任务自己的下载结果 id（delete_file_id），文件夹移动过
    也依然有效，所以不需要、也不会去列任何目录。
    """
    hashes = db.focused_hashes(conn)
    now = int(time.time())

    def progress(msg: str) -> dict:
        return {"type": "progress", "message": msg}

    sa_tasks: list[dict] = []
    pages = 0
    for stat, label in ((12, "下载中"), (11, "成功")):
        page, page_count = 1, 0
        while True:
            if pages:
                time.sleep(config.PAGE_DELAY)
            d = client.list_tasks(page, config.DEFAULT_PAGE_SIZE, stat)
            rows = d.get("tasks") or []
            pages += 1
            sa = [t for t in rows if str(t.get("info_hash") or "").lower() in hashes]
            db.upsert_tasks(conn, sa, now)
            sa_tasks.extend(sa)
            page_count = int(d.get("page_count") or 0)
            yield progress(f"115「{label}」任务列表 {page}/{page_count or '?'} 页")
            if not rows or (page_count and page >= page_count):
                break
            page += 1

    shared = {r[0] for r in conn.execute(
        "SELECT si.btih FROM share_items si JOIN shares s ON s.share_code = si.share_code "
        "WHERE s.share_state IN (?, ?)", SHARE_ACTIVE_STATES)}
    candidates: list[ShareTarget] = []
    excluded: dict[str, int] = dict.fromkeys(EXCLUDED_LABEL, 0)
    for t in sa_tasks:
        if t.get("display_status") in ACTIVE_DISPLAY:
            excluded["active"] += 1
            continue
        if t.get("display_status") != "finished" or not _task_fid(t):
            continue  # 失败 / 违规，或已完成却没有下载结果 id：无可分享
        h = str(t.get("info_hash") or "").lower()
        if float(t.get("percentDone") or 0) < 100:
            excluded["incomplete"] += 1
        elif h in shared:
            excluded["shared"] += 1
        else:
            candidates.append(ShareTarget(h, str(t.get("name") or ""), _task_fid(t),
                                          int(t.get("add_time") or 0), int(t.get("size") or 0),
                                          str(t.get("wp_path_id") or "")))
    # 按添加时间先后分批：先下载的先分享
    candidates.sort(key=lambda c: (c.add_time, c.btih))
    return {"candidates": candidates, "excluded": excluded, "pages": pages}


def plan_batches(targets: list[ShareTarget], per_share: int) -> list[list[ShareTarget]]:
    """按任务的保存目录分组（115 要求一个分享里的条目在同一目录），组内每 per_share 个一批。"""
    groups: dict[str, list[ShareTarget]] = {}
    for t in targets:
        groups.setdefault(t.wp_path_id, []).append(t)
    return [batch for items in groups.values() for batch in chunks(items, per_share)]


def dir_name(client: client115.Client115, cid: str) -> str:
    """目录名（取面包屑最后一节）；空目录 id = 115 默认离线目录。"""
    if not cid:
        return "115 默认离线目录"
    try:
        return client.folder_name(cid)
    except (client115.ApiError115, client115.CookieError):
        return cid


def _run_scan(conn: sqlite3.Connection, client: client115.Client115) -> dict:
    gen = scan_share_tasks(conn, client)
    while True:
        try:
            next(gen)
        except StopIteration as e:
            return e.value


def share_preview(conn: sqlite3.Connection, client: client115.Client115,
                  per_share: int = config.SHARE_BATCH) -> dict:
    """预演：将创建多少个分享、每个多少个种子、按目录怎么分组，以及被排除的任务。不写 115。"""
    per_share = config.clamp(int(per_share or config.SHARE_BATCH), *config.SHARE_BATCH_RANGE)
    plan = _run_scan(conn, client)
    batches = plan_batches(plan["candidates"], per_share)
    groups: dict[str, dict] = {}
    for b in batches:
        g = groups.setdefault(b[0].wp_path_id, {"wp_path_id": b[0].wp_path_id, "count": 0, "shares": 0})
        g["count"], g["shares"] = g["count"] + len(b), g["shares"] + 1
    for g in groups.values():
        g["name"] = dir_name(client, g["wp_path_id"])
    return {"total": len(plan["candidates"]), "per_share": per_share, "batches": [len(b) for b in batches],
            "groups": list(groups.values()), "excluded": plan["excluded"], "pages": plan["pages"],
            "quota": share_quota(conn)}


def _merge_share(record: dict, fields: dict) -> None:
    """用 115 接口返回的字段更新分享记录：只覆盖接口带了值的字段。

    ``share/updateshare`` 的响应只有部分字段（没有链接，也不回显提取码），整体覆盖会把 share/send 拿到的值清空。
    """
    record.update({k: v for k, v in fields.items() if v})


def _one_share(conn: sqlite3.Connection, client: client115.Client115, items: list[ShareTarget],
               receive_code: str) -> dict:
    """创建一个分享并入库：share/send → updateshare（长期 + 提取码）。

    发之前先看今天的额度（用完了抛 ShareQuotaExhausted）、等够间隔；所有创建分享的路径都经过这里。
    新建的大分享 115 要处理很久，刚建完不去查状态：分享信息以这两个接口的响应为准，状态记为「处理中」，
    之后由用户手动「刷新状态」更新。
    """
    if share_quota(conn)["left"] <= 0:
        raise ShareQuotaExhausted()
    _pace_share_send()
    now = int(time.time())
    sent = client.share_send([it.fid for it in items])
    code = str(sent.get("share_code") or "")
    record = {**client115.share_fields(sent), "share_code": code, "wp_path_id": items[0].wp_path_id,
              "created_at": now, "count": len(items)}
    rows = [{"btih": it.btih, "share_code": code, "cid": it.fid, "name": it.name} for it in items]
    try:
        _merge_share(record, client115.share_fields(client.share_update(code, receive_code)))
        if receive_code:
            record["receive_code"] = receive_code  # updateshare 不回显提取码：设了自定义提取码就以它为准
        # updateshare 成功 = 已改为长期有效（它也不回显）：share/send 报的默认 15 天作废
        record["share_duration"] = record["share_ex_time"] = config.SHARE_DURATION
        if not record["share_state_text"]:
            record["share_state_text"] = "处理中" if record["share_state"] == 0 else record["share_state_text"]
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
                 receive_code: str, results: dict) -> None:
    """为一个批次的种子创建分享，结果写进 results（shares / failed / errors / failures）。

    整批被 115 拒绝时对半拆分后重试：文件数超过上限的批次会被拆小，个别有问题的种子会被隔离成
    单个失败而不影响其余。登录失效、账号被限制分享，或失败次数超过 SHARE_MAX_ERRORS（次数上限、
    系统错误 ...）时中止。
    """
    try:
        results["shares"].append(_one_share(conn, client, items, receive_code))
    except (client115.ApiError115, client115.CookieError) as e:
        if isinstance(e, (client115.LoginExpired, client115.CookieError)):
            raise
        if isinstance(e, client115.ShareRestricted):  # 账号级的：拆分重试只是多打几次被拒的请求，由调用方中止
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
        _share_batch(conn, client, items[:half], receive_code, results)
        _share_batch(conn, client, items[half:], receive_code, results)


def share_stream(conn: sqlite3.Connection, client: client115.Client115, receive_code: str = "",
                 per_share: int = config.SHARE_BATCH) -> Iterator[dict]:
    """把离线任务里可分享的种子分批创建 115 分享链接，以事件流形式产出进度。"""
    with exclusive():
        yield from _share(conn, client, receive_code, per_share)


def _share(conn: sqlite3.Connection, client: client115.Client115, receive_code: str,
           per_share: int) -> Iterator[dict]:
    receive_code = (receive_code or "").strip()
    per_share = config.clamp(int(per_share or config.SHARE_BATCH), *config.SHARE_BATCH_RANGE)
    plan = yield from scan_share_tasks(conn, client)
    targets = plan["candidates"]
    batches = plan_batches(targets, per_share)
    yield {"type": "start", "total": len(targets), "shares": len(batches), "per_share": per_share,
           "excluded": plan["excluded"]}

    results: dict[str, Any] = {"shares": [], "failed": [], "errors": [], "failures": 0}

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
        yield {"type": "progress",
               "message": f"创建第 {no}/{len(batches)} 个分享（{len(batch)} 个种子）…" + _wait_suffix()}
        first = len(results["shares"])
        try:
            _share_batch(conn, client, batch, receive_code, results)
        except ShareQuotaExhausted:  # 今天的额度用完了：停下并说明还剩多少没处理（这一批可能拆分后建了一部分）
            shared = sum(s["count"] for s in results["shares"])
            yield {**done(), "notice": _quota_notice(len(targets) - shared - len(results["failed"]))}
            return
        except ShareConfigError as e:
            yield {"type": "step", "no": no, "count": e.record["count"], "ok": False,
                   "message": e.message, **_public_share(e.record)}
            yield {**done(), "type": "error", "message": e.message}
            return
        except client115.ShareRestricted as e:  # 不拆分重试，之后的批次也不再试
            yield {"type": "step", "no": no, "count": len(batch), "ok": False,
                   "message": f"{RESTRICTED_TEXT}（{e.message}）"}
            yield {**done(), "type": "error", "message": _restricted_abort("个分享", len(batches) - no)}
            return
        except (client115.ApiError115, client115.CookieError) as e:
            yield {"type": "step", "no": no, "count": len(batch), "ok": False, "message": str(e)}
            yield {**done(), "type": "error", "message": f"第 {no} 个分享创建失败，已中止：{e}"}
            return
        # 一个批次可能被拆成多个分享；进度按已分享的种子数推进
        for s in results["shares"][first:]:
            yield {"type": "step", "count": s["count"], "ok": True, "message": "", **_public_share(s)}
    yield done()


SINGLE_EXCLUDED_LABEL = {"unknown": "不在种子里", "notask": "115 上没有离线任务", "unfinished": "未 100% 完成",
                         "nofid": "没有下载结果 id", "shared": "已在有效分享中"}
SINGLE_SQL = ("SELECT info_hash, name, display_status, percent_done, add_time, size, wp_path_id, file_id "
              "FROM tasks WHERE info_hash IN (%s)")


def _load_tasks(conn: sqlite3.Connection, hashes_: list[str]) -> dict[str, sqlite3.Row]:
    rows = {}
    for part in chunks(hashes_, 500):  # SQLite 对 IN 里 ? 的个数有上限
        rows.update((r["info_hash"], r) for r in conn.execute(SINGLE_SQL % ",".join("?" * len(part)), part))
    return rows


def _classify_single(row: sqlite3.Row, targets: list, excluded: dict) -> bool:
    """一条已入库的任务：未完成 → 跳过；已完成 100% 且有下载结果 id → 可单独分享。
    返回 True = 已完成 100% 但还没有下载结果 id，要拉一遍任务列表才能判定。"""
    if row["display_status"] != "finished" or float(row["percent_done"] or 0) < 100:
        excluded.setdefault("unfinished", []).append(row["info_hash"])
        return False
    if not row["file_id"]:
        return True
    targets.append(ShareTarget(row["info_hash"], row["name"], str(row["file_id"]), int(row["add_time"] or 0),
                               int(row["size"] or 0), str(row["wp_path_id"] or "")))
    return False


def classify_singles(conn: sqlite3.Connection, btih_list: Iterable[str]) -> dict:
    """只看库，把要单独分享的种子分三类（不碰 115）。

    targets：可直接分享；pending：已完成但库里还没有下载结果 id（或任务还没同步到库里），要拉一遍任务列表才能判定；
    excluded：按原因跳过——不在种子里、未 100% 完成、已在有效（且不含隐藏文件）的分享里。
    """
    wanted = list(dict.fromkeys(str(h).strip().lower() for h in btih_list if str(h).strip()))
    excluded: dict[str, list[str]] = {}
    in_lib = set()
    for part in chunks(wanted, 500):
        in_lib.update(r[0] for r in conn.execute(
            "SELECT btih FROM torrents WHERE btih IN (%s)" % ",".join("?" * len(part)), part))
    excluded["unknown"] = [h for h in wanted if h not in in_lib]
    todo = [h for h in wanted if h in in_lib]
    # 已在有效分享里且分享没被标记「含隐藏文件」的不再单独分享（标记了的正是要拆出来的）
    shared = set()
    for part in chunks(todo, 500):
        shared.update(r[0] for r in conn.execute(
            "SELECT si.btih FROM share_items si JOIN shares s ON s.share_code = si.share_code "
            "WHERE s.share_state IN (?, ?) AND s.have_vio <> 1 AND si.btih IN (%s)" % ",".join("?" * len(part)),
            [*SHARE_ACTIVE_STATES, *part]))
    excluded["shared"] = [h for h in todo if h in shared]
    todo = [h for h in todo if h not in shared]
    targets: list[ShareTarget] = []
    pending: list[str] = []
    rows = _load_tasks(conn, todo)
    for h in todo:
        row = rows.get(h)
        if row is None or _classify_single(row, targets, excluded):
            pending.append(h)
    return {"targets": targets, "pending": pending, "excluded": excluded, "selected": len(wanted)}


def resolve_singles(conn: sqlite3.Connection, client: client115.Client115, plan: dict) -> tuple[list, dict]:
    """补上 pending 的判定：拉一遍 115 任务列表（只读，顺带把下载结果 id 入库）再看。按添加时间先后排列。"""
    targets, excluded = list(plan["targets"]), {k: list(v) for k, v in plan["excluded"].items()}
    if plan["pending"]:
        _run_scan(conn, client)
        rows = _load_tasks(conn, plan["pending"])
        for h in plan["pending"]:
            row = rows.get(h)
            if row is None:
                excluded.setdefault("notask", []).append(h)
            elif _classify_single(row, targets, excluded):
                excluded.setdefault("nofid", []).append(h)
    targets.sort(key=lambda c: (c.add_time, c.btih))
    return targets, excluded


def preview_single(conn: sqlite3.Connection, btih_list: Iterable[str]) -> dict:
    """预演（只读库，不碰 115）：选中的种子里多少个可单独分享、多少个跳过及原因。
    pending 的要拉过任务列表才能判定，预演时先算进去。"""
    plan = classify_singles(conn, btih_list)
    ready, pending = len(plan["targets"]), len(plan["pending"])
    return {"selected": plan["selected"], "total": ready + pending, "ready": ready, "pending": pending,
            "excluded": {k: len(v) for k, v in plan["excluded"].items() if v}, "quota": share_quota(conn)}


CANCELLED_STATE = (4, "已取消")  # 115 取消分享后的状态


def _vio_origins(conn: sqlite3.Connection, hashes: Iterable[str]) -> set[str]:
    """这些种子当前所在的「含隐藏文件」分享：拆空后要在 115 上取消。"""
    codes: set[str] = set()
    for part in chunks(list(hashes), 500):
        codes.update(r[0] for r in conn.execute(
            "SELECT si.share_code FROM share_items si JOIN shares s ON s.share_code = si.share_code "
            "WHERE s.have_vio = 1 AND si.btih IN (%s)" % ",".join("?" * len(part)), part))
    return codes


def _cancel_origins(conn: sqlite3.Connection, client: client115.Client115, codes: Iterable[str]) -> dict:
    """拆完后取消原来的「含隐藏文件」分享（链接失效，文件不动）。只有种子都改记走了的才取消。

    返回 {"cancelled": [分享码], "kept": ["分享码：保留原因"]}。登录失效直接抛出。
    """
    out: dict[str, list[str]] = {"cancelled": [], "kept": []}
    for code in sorted(set(codes)):
        left = conn.execute("SELECT COUNT(*) FROM share_items WHERE share_code = ?", (code,)).fetchone()[0]
        if left:
            out["kept"].append(f"{code}：还有 {left} 个种子未重建")
            continue
        try:
            client.share_cancel(code)
        except (client115.ApiError115, client115.CookieError) as e:
            if isinstance(e, (client115.LoginExpired, client115.CookieError)):
                raise
            out["kept"].append(f"{code}：取消失败（{getattr(e, 'message', None) or e}），可到 115 网页操作")
            continue
        db.set_share_state(conn, code, *CANCELLED_STATE, int(time.time()))
        out["cancelled"].append(code)
    return out


def _share_single(conn: sqlite3.Connection, client: client115.Client115, btih_list: Iterable[str],
                  receive_code: str) -> Iterator[dict]:
    """为每个种子各建一个分享，产出事件流。单个被 115 拒绝只跳过它自己；登录失效、账号被限制分享、
    失败次数超过 SHARE_MAX_ERRORS、或分享建成但设置失败时中止（已建成的保留）；今天的分享额度用完时
    干净地停下（done 事件带 notice）。

    正常跑完或额度用完停下时，这些种子原来所在的「含隐藏文件」分享如果被拆空了，就在 115 上取消
    （done 事件带 cancelled / kept）；出错中止时不取消。
    """
    receive_code = (receive_code or "").strip()
    yield {"type": "progress", "message": "解析选中的种子…"}
    plan = classify_singles(conn, btih_list)
    if plan["pending"]:
        yield {"type": "progress",
               "message": f"正在拉取 115 任务列表补下载结果 id（{len(plan['pending'])} 个种子）…"}
    targets, excluded = resolve_singles(conn, client, plan)
    origins = _vio_origins(conn, [t.btih for t in targets])  # 改记之前先记下它们原来所在的分享
    yield {"type": "start", "total": len(targets), "shares": len(targets), "per_share": 1,
           "excluded": {k: len(v) for k, v in excluded.items() if v}}

    results: dict[str, Any] = {"shares": [], "failed": [], "errors": [], "failures": 0}

    def done(cancel: bool = False) -> dict:
        created = results["shares"]
        ev = {"type": "done",
              "summary": {"created": len(created), "shared": len(created), "failed": len(results["failed"])},
              "errors": list(results["errors"]),
              "shares": [{**_public_share(rec), "count": 1, "btih": t.btih, "name": t.name} for t, rec in created]}
        if cancel:
            ev.update(_cancel_origins(conn, client, origins))
        return ev

    for no, t in enumerate(targets, 1):
        yield {"type": "progress", "message": f"({no}/{len(targets)}) {t.name[:60]}" + _wait_suffix()}
        try:
            record = _one_share(conn, client, [t], receive_code)
        except ShareQuotaExhausted:  # 今天的额度用完了：拆空的原分享照样取消，其余的明天继续
            yield {**done(cancel=True), "notice": _quota_notice(len(targets) - no + 1)}
            return
        except ShareConfigError as e:
            results["shares"].append((t, e.record))
            yield {"type": "step", "no": no, "btih": t.btih, "name": t.name, "count": 1, "ok": False,
                   "message": e.message, **_public_share(e.record)}
            yield {**done(), "type": "error", "message": e.message}
            return
        except (client115.ApiError115, client115.CookieError) as e:
            if isinstance(e, (client115.LoginExpired, client115.CookieError)):
                raise
            restricted = isinstance(e, client115.ShareRestricted)
            msg = (f"{RESTRICTED_TEXT}（{e.message}）" if restricted
                   else f"115 拒绝了这个种子的分享：{getattr(e, 'message', None) or e}")
            results["failures"] += 1
            results["failed"].append(t.btih)
            results["errors"].append(f"{t.name[:60]}：{msg}")
            yield {"type": "step", "no": no, "btih": t.btih, "name": t.name, "count": 1, "ok": False, "message": msg}
            if restricted:  # 账号级的：后面的也一定被拒，不再试（原分享也不取消）
                yield {**done(), "type": "error", "message": _restricted_abort("个种子", len(targets) - no)}
                return
            if results["failures"] > config.SHARE_MAX_ERRORS:
                yield {**done(), "type": "error",
                       "message": f"创建分享已失败 {results['failures']} 次，已中止（最后一次：{msg}）"}
                return
            continue
        results["shares"].append((t, record))
        yield {"type": "step", "no": no, "btih": t.btih, "name": t.name, "count": 1, "ok": True, "message": "",
               **_public_share(record)}
    yield done(cancel=True)


def share_single_stream(conn: sqlite3.Connection, client: client115.Client115, btih_list: Iterable[str],
                        receive_code: str = "") -> Iterator[dict]:
    """为选中的每个种子各创建一个单独的分享（列表每行的「创建分享」和「逐个分享选中」共用）。

    「含隐藏文件」是分享级的标记，看不出批里是哪个种子；把种子逐个单独分享，各自的标记就能说明问题。
    种子在库里改记到新的单独分享；全部跑完后，被拆空的「含隐藏文件」原分享会在 115 上取消。
    """
    with exclusive():
        yield from _share_single(conn, client, btih_list, receive_code)


def vio_share_items(conn: sqlite3.Connection, share_code: str | None = None) -> list[tuple[str, str]]:
    """含隐藏文件、且不止一个种子的分享及其种子 (share_code, btih)，按分享创建先后、分享内先后。

    只有 1 个种子的分享拆不拆都一样（被隐藏的就是这个种子自己），不重建。给了 share_code 只取这一个分享。
    """
    sql = ("SELECT s.share_code, si.btih FROM share_items si JOIN shares s ON s.share_code = si.share_code "
           "WHERE s.have_vio = 1")
    params: list = []
    if share_code:
        sql += " AND s.share_code = ?"
        params.append(share_code)
    rows = conn.execute(sql + " ORDER BY s.created_at, s.share_code, si.shared_at, si.btih", params).fetchall()
    counts: dict[str, int] = {}
    for code, _ in rows:
        counts[code] = counts.get(code, 0) + 1
    return [(code, btih) for code, btih in rows if counts[code] > 1]


def preview_rebuild(conn: sqlite3.Connection, share_code: str | None = None) -> dict:
    """预演（只看库，不碰 115）：含隐藏文件的分享里的种子，多少个可以各建一个单独分享。"""
    items = vio_share_items(conn, share_code)
    counts: dict[str, int] = {}
    for code, _ in items:
        counts[code] = counts.get(code, 0) + 1
    return {**preview_single(conn, [btih for _, btih in items]),
            "shares": [{"share_code": code, "count": n} for code, n in counts.items()]}


def rebuild_stream(conn: sqlite3.Connection, client: client115.Client115, share_code: str | None = None,
                   receive_code: str = "") -> Iterator[dict]:
    """一键重建含隐藏文件的分享：里面不止一个种子时，每个种子各建一个单独分享，事件流同「逐个分享选中」。

    「含隐藏文件」是分享级的标记，看不出批里是哪个种子被隐藏；逐个单独分享后各自的标记就说明了问题。
    种子在库里改记到新的单独分享；全部跑完后被拆空的原分享在 115 上取消（见 _share_single），
    有失败或中止则保留。
    """
    with exclusive():
        yield from _share_single(conn, client, [btih for _, btih in vio_share_items(conn, share_code)], receive_code)


def refresh_shares(conn: sqlite3.Connection, client: client115.Client115) -> dict:
    """用 115 刷新本工具创建的分享的状态（处理中 → 正常 / 违规 / 已取消 ...）。只读 115。

    只在用户点「刷新状态」时调用：大分享 115 要处理很久，不做自动轮询。一次拉分享列表（每页 500 条），
    状态、提取码、大小和 have_vio_file 都从列表里取，不逐个查询（share/snap 连续几十次就会被 115 限流）。
    115 会把判为违规的文件对匿名访客隐藏（本人登录看是完整的），这种分享里的种子别人下不全，不能认领。
    """
    known = {r[0] for r in conn.execute("SELECT share_code FROM shares")}
    if not known:
        return {"total": 0, "updated": 0, "missing": 0, "vio": 0}
    now, seen, flags, offset, total = int(time.time()), set(), {}, 0, 0
    while True:
        d = client.share_list(offset)
        updates = [it for it in d["items"] if it["share_code"] in known]
        seen.update(it["share_code"] for it in updates)
        for it in updates:  # 列表里只有含隐藏文件的分享才带 have_vio_file=1，不带 = 不含
            flags[it["share_code"]] = 1 if it["have_vio_file"] == 1 else 0
        if updates:
            db.upsert_shares(conn, updates, checked_at=now)
        total, offset = d["count"], offset + len(d["items"])
        if not d["items"] or offset >= total or offset >= config.SHARE_LIST_MAX:
            break
    for code, have_vio in flags.items():
        db.set_share_vio(conn, code, have_vio, now)
    return {"total": total, "updated": len(seen), "missing": len(known - seen), "vio": sum(flags.values())}
