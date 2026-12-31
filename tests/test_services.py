"""services：115 同步（过滤/早停/清理）、分类、分批提交事件流。"""

from __future__ import annotations

import json
import time

import pytest

from app import client115, config, db, services
from tests.conftest import Fake115, hashes, make_task, make_torrent


def page(tasks, count=None, page_count=None, quota=100):
    return {"state": True, "tasks": tasks, "count": count if count is not None else len(tasks),
            "page_count": page_count if page_count is not None else 1, "quota": quota, "total": 2000}


OTHER = [make_task(h) for h in hashes(6, prefix="f")]  # 不在种子库里的个人任务


def test_sync_115_by_status_fetches_active_failed_fully_and_stops_early_on_finished(conn, no_sleep):
    """默认按状态拉：下载中 / 失败列表拉完，成功列表遇到没有 SaveAnna 任务的页即停。"""
    focus = hashes(6)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    client = Fake115({
        (12, 1): page([make_task(focus[0], display="downloading"), make_task(focus[1], display="waiting"), OTHER[0]], count=3, page_count=1),
        (9, 1): page([make_task(focus[2], display="failed"), OTHER[1]], count=3, page_count=2),
        (9, 2): page([make_task(focus[3], display="failed"), OTHER[2]], count=3, page_count=2),
        (11, 1): page([make_task(focus[4], display="finished")] + OTHER[3:], count=1000, page_count=3),
        (11, 2): page(OTHER, count=1000, page_count=3),
    })
    r = services.sync_115(conn, client, 500, 3, auto=False)
    assert [(c[1], c[3]) for c in client.calls if c[0] == "list_tasks"] == [(1, 12), (1, 9), (2, 9), (1, 11), (2, 11)]
    assert r["mode"] == "incremental" and r["pages_fetched"] == 5 and r["stopped_by"] == "early"
    assert r["tasks_kept"] == 5 and r["tasks_changed"] == 5 and r["counts"] == {"active": 3, "failed": 3, "finished": 1000}
    assert r["quota"] == 100 and r["pending_missing"] == 0 and db.tasks_count(conn) == 5


def test_sync_115_by_status_refreshes_active_and_counts_changes(conn, no_sleep):
    """再同步一次：状态没变则 changed=0；进行中的任务无论藏在成功列表多深都要找到。"""
    focus = hashes(4)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    db.upsert_tasks(conn, [make_task(focus[0], display="downloading"), make_task(focus[1], display="failed"),
                           make_task(focus[2], display="finished"), make_task(focus[3], display="downloading")], 1)
    client = Fake115({
        (12, 1): page([], count=0, page_count=0),                       # 0 和 3 都离开了下载中
        (9, 1): page([make_task(focus[1], display="failed"), make_task(focus[3], display="failed")], count=2, page_count=1),
        (11, 1): page([make_task(focus[2], display="finished")] + OTHER, count=1000, page_count=4),
        (11, 2): page(OTHER, count=1000, page_count=4),                 # 没有 SaveAnna，但 0 还没找到 → 不停
        (11, 3): page([make_task(focus[0], display="finished")], count=1000, page_count=4),
    })
    r = services.sync_115(conn, client, 500, 3, auto=True)
    # 第 3 页找到 0 之后还不会停（这一页有 SaveAnna 任务），第 4 页没有 → 停
    assert [(c[1], c[3]) for c in client.calls if c[0] == "list_tasks"] == [(1, 12), (1, 9), (1, 11), (2, 11), (3, 11), (4, 11)]
    assert r["stopped_by"] == "end" and r["pending_missing"] == 0 and r["tasks_changed"] == 2  # 0、3 状态变了
    rows = {row[0]: row[1] for row in conn.execute("SELECT info_hash, display_status FROM tasks")}
    assert rows[focus[0]] == "finished" and rows[focus[3]] == "failed"


def test_sync_115_by_status_reports_truncation_and_missing(conn, no_sleep):
    focus = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    db.upsert_tasks(conn, [make_task(focus[0], display="finished")], 1)
    # 非自动模式、最大 1 页：下载中列表有 2 页 → 没拉完 → 提示；stale 不会被清理
    client = Fake115({(12, 1): page([make_task("f" * 40)], count=600, page_count=2),
                      (9, 1): page([make_task(focus[0], display="finished")], count=1, page_count=1)})
    r = services.sync_115(conn, client, 500, 1, auto=False, must_find={focus[1]})
    assert "上限 1 页" in r["hint"] and r["tasks_removed"] == 0 and r["pending_missing"] == 1
    # 自动模式下没找到 must_find → 单独提示
    client = Fake115({(12, 1): page([], count=0, page_count=0), (9, 1): page([], count=0, page_count=0),
                      (11, 1): page([], count=0, page_count=0)})
    r = services.sync_115(conn, client, 500, 3, auto=True, must_find={focus[1]})
    assert r["pending_missing"] == 1 and "未在任何状态列表里找到" in r["hint"]


def test_sync_115_full_coverage_removes_missing_tasks(conn, no_sleep):
    focus = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    db.upsert_tasks(conn, [make_task(focus[1], display="failed")], 0)
    client = Fake115({1: page([make_task(focus[0], display="finished")], count=1000, page_count=50)})
    r = services.sync_115(conn, client, 500, 3, auto=True, full=True)
    assert r["mode"] == "full" and r["stopped_by"] == "end" and r["tasks_removed"] == 1
    assert r["count"] == 1000 and r["page_count"] == 50 and r["counts"] == {}
    assert [row[0] for row in conn.execute("SELECT info_hash FROM tasks")] == [focus[0]]


def test_sync_115_full_auto_ignores_max_pages(conn, no_sleep):
    focus = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    client = Fake115({1: page([make_task(focus[0])], count=1000, page_count=50), 2: page([make_task(focus[1])], count=1000, page_count=50)})
    r = services.sync_115(conn, client, 500, 1, auto=True, full=True)
    assert r["pages_fetched"] == 3 and r["stopped_by"] == "end"  # 第 3 页为空 → 列表到底
    assert r["quota"] == 100  # 空页不覆盖已取到的配额


def test_classify(conn):
    ids = hashes(6)
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    db.upsert_tasks(conn, [make_task(ids[1], display="failed", url="magnet:?stored"),
                           make_task(ids[2], display="downloading"),
                           make_task(ids[3], display="forbidden"),
                           make_task(ids[4], display="weird"),
                           make_task(ids[5], display="finished") | {"percentDone": 99}], 1)
    c = services.classify(conn, ids + ["0" * 40, ids[1]])
    assert [h for h, _ in c["new"]] == [ids[0]]
    # 失败 和 已完成但进度 <100%（不完整）都可重新提交
    assert [h for h, _ in c["retry"]] == [ids[1], ids[5]]
    assert c["retry"][0][1] == "magnet:?stored"
    assert c["skipped"] == {"downloading": 1, "forbidden": 1, "weird": 1}
    assert c["unknown"] == 1


def test_is_incomplete():
    assert services.is_incomplete("finished", 99) and services.is_incomplete("finished", 99.9)
    assert not services.is_incomplete("finished", 100)
    assert not services.is_incomplete("failed", 50) and not services.is_incomplete(None, None)


def test_build_magnet_format():
    m = services.build_magnet("AB" * 20, "r_1,libgen.torrent")
    assert m.startswith("magnet:?xt=urn:btih:" + "ab" * 20 + "&dn=r_1%2Clibgen.torrent&tr=")
    assert m.count("&tr=") == 8  # 8 个 tracker


def test_submit_stream_batches_and_order(conn, no_sleep):
    new = hashes(120, prefix="n")
    retry = hashes(3, prefix="r")
    skip = hashes(1, prefix="s")
    db.replace_torrents(conn, [make_torrent(h) for h in new + retry + skip], 1)
    db.upsert_tasks(conn, [make_task(h, display="failed", url=f"magnet:?stored_{i}") for i, h in enumerate(retry)]
                    + [make_task(skip[0], display="finished")], 1)
    client = Fake115({(12, 1): page([make_task(h) for h in new[:2] + retry], count=3000, page_count=1),
                      (9, 1): page([], count=0, page_count=0), (11, 1): page([], count=0, page_count=0)})
    events = list(services.submit_stream(conn, client, new + retry + skip, "359"))
    kinds = [e["type"] for e in events]
    assert kinds[0] == "start" and kinds[-1] == "done"
    start = events[0]
    assert start["new"] == 120 and start["retry"] == 3 and start["skipped"] == {"finished": 1} and start["steps"] == 4
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["kind"], s["step"], s["count"], s["ok"]) for s in steps] == [
        ("retry", "delete", 3, True), ("retry", "add", 3, True), ("submit", "add", 115, True), ("submit", "add", 5, True)]
    adds = [c for c in client.calls if c[0] == "add_tasks"]
    assert adds[0][1] == ["magnet:?stored_0", "magnet:?stored_1", "magnet:?stored_2"] and adds[0][2] == "359"
    assert len(adds[1][1]) == 115 and len(adds[2][1]) == 5
    assert adds[1][1][0] == services.build_magnet(new[0], f"t_{new[0][:6]}.torrent")
    list_calls = [(c[1], c[3]) for c in client.calls if c[0] == "list_tasks"]
    assert list_calls == [(1, 12), (1, 12), (1, 9), (1, 11)]  # 先读提交前配额，再按状态刷新任务
    done = events[-1]
    assert done["summary"] == {"added": 120, "retried": 3, "delete_failed": 0, "add_failed": 0}
    assert done["sync"]["tasks_kept"] == 5
    # 结束事件带逐条结果：前端据此把成功的从选中里移除
    assert sorted(done["ok"]) == sorted(new + retry) and done["failed"] == []
    logs = conn.execute("SELECT kind, step, ok FROM action_logs").fetchall()
    assert len(logs) == 2 * 3 + 120 and all(r["ok"] == 1 for r in logs)


def test_submit_reports_success_count_from_quota_change(conn, no_sleep):
    ids = hashes(3)
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    client = Fake115({(12, 1): page([], quota=17, page_count=1),
                      (9, 1): page([], quota=17, page_count=1),
                      (11, 1): page([make_task(h) for h in ids], quota=17, page_count=1)})
    list_tasks = client.list_tasks
    calls = 0

    def list_tasks_with_quota(page_no, page_size, stat=None):
        nonlocal calls
        calls += 1
        result = list_tasks(page_no, page_size, stat)
        result["quota"] = 20 if calls == 1 else 17
        return result

    client.list_tasks = list_tasks_with_quota
    events = list(services.submit_stream(conn, client, ids, "1"))
    assert events[0]["quota_before"] == 20
    assert events[-1]["quota_after"] == 17
    assert events[-1]["quota_successful"] == 3


def test_submit_stream_reports_failures_and_continues(conn, no_sleep):
    ids = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    client = Fake115(fail={"delete_tasks": client115.ApiError115("task_del", "任务不存在")})
    events = list(services.submit_stream(conn, client, ids, "1"))
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["kind"], s["step"], s["count"], s["ok"]) for s in steps] == [("submit", "add", 2, True)]  # 没有失败任务：只有一次添加
    # 现在让添加失败
    db.upsert_tasks(conn, [make_task(ids[0], display="failed")], 1)
    client = Fake115(fail={"add_tasks": client115.ApiError115("add_task_urls", "链接无效")})
    events = list(services.submit_stream(conn, client, ids, "1"))
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["kind"], s["step"], s["ok"], s["message"]) for s in steps] == [
        ("retry", "delete", True, ""), ("retry", "add", False, "链接无效"), ("submit", "add", False, "链接无效")]
    assert events[-1]["summary"]["add_failed"] == 2 and events[-1]["summary"]["delete_failed"] == 0
    assert events[-1]["ok"] == [] and sorted(events[-1]["failed"]) == sorted(ids)  # 失败的保留给前端


def test_submit_stream_detects_per_url_rejection(conn, no_sleep):
    """115 添加接口整体 state=true 时仍可能逐条拒绝（result[i].state=false）。"""
    ids = hashes(3)
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    client = Fake115()
    client.add_tasks = lambda urls, wp, sign, t: (client.calls.append(("add_tasks", list(urls), wp)) or {
        "state": True, "result": [{"state": True, "info_hash": ids[0]},
                                  {"state": False, "info_hash": ids[1], "error": "链接重复"},
                                  {"state": True, "info_hash": ids[2]}]})
    events = list(services.submit_stream(conn, client, ids, "1"))
    add = [e for e in events if e["type"] == "step" and e["step"] == "add"][0]
    assert add["ok"] is False and "1/3 条被 115 拒绝：链接重复" in add["message"]
    assert events[-1]["summary"]["added"] == 2 and events[-1]["summary"]["add_failed"] == 1
    assert sorted(events[-1]["ok"]) == sorted([ids[0], ids[2]]) and events[-1]["failed"] == [ids[1]]
    bad = {r["info_hash"] for r in conn.execute("SELECT info_hash FROM action_logs WHERE ok = 0")}
    assert bad == {ids[1]}


def test_submit_stream_aborts_on_login_expired(conn, no_sleep):
    ids = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    db.upsert_tasks(conn, [make_task(ids[0], display="failed")], 1)
    client = Fake115(fail={"delete_tasks": client115.LoginExpired("task_del", "Cookie 已失效")})
    events = list(services.submit_stream(conn, client, ids, "1"))
    assert events[-1]["type"] == "error" and "Cookie" in events[-1]["message"]
    assert not any(c[0] == "add_tasks" for c in client.calls)


def test_submit_over_limit_is_rejected(conn):
    ids = hashes(2001)
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    events = list(services.submit_stream(conn, Fake115(), ids, "1"))
    assert events[0]["type"] == "error" and "2000" in events[0]["message"]


def test_account_info_merges_and_caches(monkeypatch):
    services._account_cache.update(data=None, at=0.0)
    fake = Fake115()
    a = services.account_info(fake)
    assert (a["user_name"], a["user_id"], a["used"], a["total"], a["remain"], a["cached"]) == ("测试账号", "123", 250, 1000, 750, False)
    assert ("user_info",) in fake.calls and ("storage_info",) in fake.calls
    # 5 分钟内再取走缓存，不请求 115；refresh=True 强制刷新
    n = len(fake.calls)
    assert services.account_info(fake)["cached"] is True and len(fake.calls) == n
    services.account_info(fake, refresh=True)
    assert len(fake.calls) == n + 2
    monkeypatch.setattr(services, "ACCOUNT_TTL", 0)
    services.account_info(fake)
    assert len(fake.calls) == n + 4


def test_exclusive_lock_rejects_concurrent_run(conn):
    with services.exclusive():
        with pytest.raises(services.Busy):
            services.sync_115(conn, Fake115(), 500, 3, True)
        with pytest.raises(services.Busy):
            list(services.submit_stream(conn, Fake115(), ["a" * 40], "1"))
        with pytest.raises(services.Busy):
            list(services.share_stream(conn, Fake115()))


# ---- 链接分享 ----

def share_setup(conn):
    """115 任务：3 个可分享、1 个下载中、1 个不完整、1 个已在有效分享里、1 个所在分享已失效（可重新分享）、
    1 个失败；另有个人下载。没有目录列表：分享对象全部来自任务。"""
    ok = hashes(3, prefix="a")
    dl, inc, sh, inv, failed, personal = "b" * 40, "c" * 40, "d" * 40, "e" * 40, "8" * 40, "9" * 40
    db.replace_torrents(conn, [make_torrent(h) for h in ok + [dl, inc, sh, inv, failed]], 1)
    db.upsert_shares(conn, [
        {"share_code": "old1", "share_url": "https://115cdn.com/s/old1", "receive_code": "1111",
         "share_state": 1, "share_state_text": "正常", "created_at": 1},
        {"share_code": "old2", "share_url": "https://115cdn.com/s/old2", "receive_code": "2222",
         "share_state": 4, "share_state_text": "已取消", "created_at": 2}], created_at=1)
    db.upsert_share_items(conn, [{"btih": sh, "share_code": "old1", "cid": "d0", "name": "d"},
                                 {"btih": inv, "share_code": "old2", "cid": "e0", "name": "e"}], 1)
    finished = [make_task(ok[i], fid=f"a{i}", add_time=1700000000 + i) for i in range(3)] + [
        make_task(inc, fid="c0", percent=99), make_task(sh, fid="d0"), make_task(inv, fid="e0", add_time=1700000010),
        make_task(failed, display="failed"), make_task(personal, fid="90")]
    client = Fake115({
        (12, 1): page([make_task(dl, display="downloading", fid="b0"), make_task("7" * 40, display="downloading")],
                      count=2, page_count=1),
        (11, 1): page(finished, count=len(finished), page_count=1),
    })
    return {"ok": ok, "dl": dl, "inc": inc, "sh": sh, "inv": inv, "failed": failed}, client


def test_share_preview_comes_from_tasks_and_writes_nothing_to_115(conn, no_sleep):
    ids, client = share_setup(conn)
    pv = services.share_preview(conn, client, per_share=3)
    # 可分享 = 已完成 100% 且未分享：a0/a1/a2 + 所在分享已失效的 e
    assert (pv["total"], pv["batches"], pv["pages"]) == (4, [3, 1], 2)
    assert pv["excluded"] == {"shared": 1, "active": 1, "incomplete": 1}
    assert pv["groups"] == [{"wp_path_id": "100", "count": 4, "shares": 2, "name": "目标"}]
    assert not client.sent  # 预演不创建分享
    # 只拉了任务列表（下载中 + 成功各 1 页）和一次目录名查询，没有列任何目录的条目
    assert [(c[1], c[3]) for c in client.calls if c[0] == "list_tasks"] == [(1, 12), (1, 11)]
    assert [c for c in client.calls if c[0] == "folder_name"] == [("folder_name", "100")]
    # 顺带把拉到的 SaveAnna 任务状态入库，个人下载不入库
    rows = {r[0] for r in conn.execute("SELECT info_hash FROM tasks")}
    assert rows == set(ids["ok"]) | {ids["dl"], ids["inc"], ids["sh"], ids["inv"], ids["failed"]}


def test_share_stream_batches_records_and_events(conn, no_sleep):
    ids, client = share_setup(conn)
    events = list(services.share_stream(conn, client, receive_code="1a2b", per_share=3))
    kinds = [e["type"] for e in events]
    assert kinds[0] == "progress" and "start" in kinds and kinds[-1] == "done"
    start = next(e for e in events if e["type"] == "start")
    assert (start["total"], start["shares"], start["per_share"], start["excluded"]["shared"]) == (4, 2, 3, 1)
    steps = [e for e in events if e["type"] == "step"]
    assert [s["count"] for s in steps] == [3, 1] and all(s["ok"] for s in steps)
    assert steps[0]["link"] == "https://115cdn.com/s/code1?password=1a2b" and steps[0]["state_text"] == "处理中"
    # 按添加时间先后分批：先下载的 a0/a1/a2 一个分享，e 单独一个；分享的是任务的下载结果 id
    assert client.sent == [["a0", "a1", "a2"], ["e0"]]
    assert [(c[1], c[2], c[3]) for c in client.calls if c[0] == "share_update"] == [("code1", "1a2b", -1), ("code2", "1a2b", -1)]
    # 大分享 115 处理很久：建完不回读状态，只用了任务列表、创建、修改三类接口
    assert {c[0] for c in client.calls} == {"list_tasks", "share_send", "share_update"}
    done = events[-1]
    assert done["summary"] == {"created": 2, "shared": 4, "failed": 0} and done["errors"] == []
    assert [(s["share_code"], s["count"]) for s in done["shares"]] == [("code1", 3), ("code2", 1)]
    rows = conn.execute("SELECT share_code, share_url, receive_code, share_ex_time, share_duration, file_size, "
                        "share_state, share_state_text, wp_path_id, created_at "
                        "FROM shares WHERE share_code LIKE 'code%' ORDER BY share_code").fetchall()
    # updateshare 不回链接、不回显提取码：链接按分享码补，自定义提取码照记，不能被空值冲掉；改成长期成功后
    # 有效期记为长期（share/send 报的默认 15 天作废）；大小取 share/send 的 total_size
    assert [tuple(r)[:9] for r in rows] == [
        ("code1", "https://115cdn.com/s/code1", "1a2b", -1, -1, 1234, 0, "处理中", "100"),
        ("code2", "https://115cdn.com/s/code2", "1a2b", -1, -1, 1234, 0, "处理中", "100")]
    assert all(r[9] > 0 for r in rows)
    items = {r[0]: r[1] for r in conn.execute("SELECT btih, share_code FROM share_items")}
    assert items == {ids["ok"][0]: "code1", ids["ok"][1]: "code1", ids["ok"][2]: "code1",
                     ids["sh"]: "old1", ids["inv"]: "code2"}  # e 的记录从已失效的 old2 改到新的 code2
    assert conn.execute("SELECT name FROM share_items WHERE btih = ?", (ids["ok"][0],)).fetchone()[0] == f"n_{ids['ok'][0][:6]}"
    # 再跑一次：都已在有效分享里，没有可分享的
    events = list(services.share_stream(conn, client))
    assert events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0} and len(client.sent) == 2


def test_one_share_when_115_omits_link_and_code(conn, no_sleep):
    """真实的 115：share/send 不一定回链接，updateshare 不回链接也不回显提取码（2026-12-29 实测，库里 71 条
    分享的链接、提取码全被冲成了空）。链接按分享码补；设了自定义提取码就以它为准，没设就保留 share/send 给的。"""
    class Bare115:
        codes = iter(["abc123", "abc124"])

        def share_send(self, fids):
            return {"share_code": next(self.codes), "receive_code": "sys0"}

        def share_update(self, code, receive_code="", share_duration=-1):
            return {"share_ex_time": -1}

    client = Bare115()
    rec = services._one_share(conn, client, [services.ShareTarget("a" * 40, "n", "f1", 1, 1)], "1a2b")
    assert services._public_share(rec) == {"share_code": "abc123", "url": "https://115cdn.com/s/abc123",
                                           "link": "https://115cdn.com/s/abc123?password=1a2b",
                                           "receive_code": "1a2b", "state_text": "处理中"}
    rec = services._one_share(conn, client, [services.ShareTarget("b" * 40, "n", "f2", 1, 1)], "")
    assert (rec["share_url"], rec["receive_code"], rec["share_ex_time"]) == ("https://115cdn.com/s/abc124", "sys0", -1)
    assert [tuple(r) for r in conn.execute("SELECT share_url, receive_code FROM shares ORDER BY share_code")] == [
        ("https://115cdn.com/s/abc123", "1a2b"), ("https://115cdn.com/s/abc124", "sys0")]


def test_share_groups_by_task_save_dir(conn, no_sleep):
    """115 要求一个分享里的条目在同一目录：按任务的保存目录分组，组内按添加时间先后分批。"""
    ids = hashes(5, prefix="a")
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    tasks = [make_task(ids[0], fid="a0", wp_path_id="200", add_time=1700000000),
             make_task(ids[1], fid="a1", add_time=1700000003),
             make_task(ids[2], fid="a2", add_time=1700000001),
             make_task(ids[3], fid="a3", add_time=1700000002),
             make_task(ids[4], fid="a4", wp_path_id="", add_time=1700000004)]
    client = Fake115({(12, 1): page([]), (11, 1): page(tasks)})
    pv = services.share_preview(conn, client, per_share=2)
    assert pv["batches"] == [1, 2, 1, 1]
    assert [(g["wp_path_id"], g["count"], g["shares"], g["name"]) for g in pv["groups"]] == [
        ("200", 1, 1, "目标"), ("100", 3, 2, "目标"), ("", 1, 1, "115 默认离线目录")]
    list(services.share_stream(conn, client, per_share=2))
    assert client.sent == [["a0"], ["a2", "a3"], ["a1"], ["a4"]]
    rows = {r[0]: r[1] for r in conn.execute("SELECT share_code, wp_path_id FROM shares")}
    assert rows == {"code1": "200", "code2": "100", "code3": "100", "code4": ""}


def simple_share_setup(conn, n=5):
    ids = hashes(n, prefix="a")
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    tasks = [make_task(h, fid=f"a{i}") for i, h in enumerate(ids)]
    return ids, Fake115({(12, 1): page([]), (11, 1): page(tasks)})


def test_share_stream_splits_batch_on_file_limit(conn, no_sleep):
    """整批因文件数超限被拒 → 对半拆分后重试。"""
    _, client = simple_share_setup(conn)
    real = client.share_send

    def send(file_ids):
        if len(file_ids) > 2:
            raise client115.ApiError115("share/send", "分享的文件数量超过上限")
        return real(file_ids)
    client.share_send = send
    events = list(services.share_stream(conn, client, per_share=5))
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["count"], s["ok"]) for s in steps] == [(2, True), (1, True), (2, True)]
    assert client.sent == [["a0", "a1"], ["a2"], ["a3", "a4"]]
    assert events[-1]["summary"] == {"created": 3, "shared": 5, "failed": 0}


def test_share_stream_skips_single_bad_seed_and_continues(conn, no_sleep):
    _, client = simple_share_setup(conn)
    real = client.share_send

    def send(file_ids):
        if file_ids == ["a1"]:
            raise client115.ApiError115("share/send", "文件违规")
        return real(file_ids)
    client.share_send = send
    events = list(services.share_stream(conn, client, per_share=1))
    done = events[-1]
    assert done["type"] == "done" and done["summary"] == {"created": 4, "shared": 4, "failed": 1}
    assert len(done["errors"]) == 1 and done["errors"][0].endswith("：文件违规")
    assert conn.execute("SELECT COUNT(*) FROM share_items").fetchone()[0] == 4


def test_share_stream_splits_single_bad_seed_out_of_batch(conn, no_sleep):
    """一批里有个别种子有问题：拆到单个后只跳过它，其余照常分享。"""
    _, client = simple_share_setup(conn, 4)
    real = client.share_send

    def send(file_ids):
        if "a2" in file_ids:
            raise client115.ApiError115("share/send", "文件包含违规内容")
        return real(file_ids)
    client.share_send = send
    events = list(services.share_stream(conn, client, per_share=4))
    done = events[-1]
    assert done["type"] == "done" and done["summary"] == {"created": 2, "shared": 3, "failed": 1}
    assert client.sent == [["a0", "a1"], ["a3"]]


def test_share_stream_aborts_when_failures_exceed_budget(conn, no_sleep, monkeypatch):
    """全局性错误（次数上限、系统错误 ...）：拆分后仍然失败，达到 SHARE_MAX_ERRORS 就中止。"""
    _, client = simple_share_setup(conn)
    client.fail["share_send"] = client115.ApiError115("share/send", "系统繁忙")
    monkeypatch.setattr(config, "SHARE_MAX_ERRORS", 2)
    events = list(services.share_stream(conn, client, per_share=5))
    assert events[-1]["type"] == "error" and "已失败 3 次" in events[-1]["message"] and "系统繁忙" in events[-1]["message"]
    assert events[-2]["ok"] is False and events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0}
    assert conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0] == 0
    # 预算之内：拆到单个后每个都失败，照样跑完并逐个记录
    monkeypatch.setattr(config, "SHARE_MAX_ERRORS", 30)
    events = list(services.share_stream(conn, client, per_share=5))
    assert events[-1]["type"] == "done" and events[-1]["summary"]["failed"] == 5 and len(events[-1]["errors"]) == 5
    # 登录失效：立即中止，不拆分
    client.fail["share_send"] = client115.LoginExpired("share/send", "Cookie 已失效")
    events = list(services.share_stream(conn, client))
    assert events[-1]["type"] == "error" and "Cookie" in events[-1]["message"]
    # 三次运行的 share_send 调用数：预算 2 时 3 次（5 → 2 → 1）；预算 30 时 5 个种子完全拆开共 9 次；登录失效 1 次
    assert len([c for c in client.calls if c[0] == "share_send"]) == 3 + 9 + 1


def test_share_stream_aborts_at_once_when_share_restricted(conn, no_sleep):
    """账号被限制分享：之后的每次都会被拒，拆分重试只是多打几次；第一次就中止，后面的批次不再试。"""
    restricted = "你已被限制分享，如有疑问请联系客服"
    _, client = simple_share_setup(conn, 10)
    client.fail["share_send"] = client115.ShareRestricted("share/send", restricted)
    events = list(services.share_stream(conn, client, per_share=5))
    step, err = events[-2], events[-1]
    assert (step["type"], step["no"], step["count"], step["ok"]) == ("step", 1, 5, False)
    assert step["message"] == f"115 已限制此账号的分享（{restricted}）"
    assert err["type"] == "error"
    assert err["message"] == "115 已限制此账号的分享，已中止，其余 1 个分享未处理；请稍后再试，仍不行就联系 115 客服"
    assert err["summary"] == {"created": 0, "shared": 0, "failed": 0}
    assert conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0] == 0
    n = len(client.calls)
    # 整批因超限被拆开，拆出来的那半被限制：另一半不再试
    del client.fail["share_send"]

    def send(file_ids):
        client.calls.append(("share_send", list(file_ids)))
        if len(file_ids) > 2:
            raise client115.ApiError115("share/send", "分享的文件数量超过上限")
        raise client115.ShareRestricted("share/send", restricted)
    client.share_send = send
    events = list(services.share_stream(conn, client, per_share=5))
    assert [c for c in client.calls[n:] if c[0] == "share_send"] == [
        ("share_send", [f"a{i}" for i in range(5)]), ("share_send", ["a0", "a1"])]
    assert events[-1]["type"] == "error" and "其余 1 个分享未处理" in events[-1]["message"]
    assert events[-2]["count"] == 5 and events[-2]["ok"] is False


def test_share_stream_config_failure_keeps_created_share(conn, no_sleep):
    """分享建成了但设置长期 / 提取码失败：照样入库并中止，提示去 115 网页调整。"""
    _, client = simple_share_setup(conn, 2)
    client.fail["share_update"] = client115.ApiError115("share/updateshare", "提取码不合法")
    events = list(services.share_stream(conn, client, receive_code="!!!!"))
    assert events[-1]["type"] == "error" and "已创建，但设置为长期 / 提取码失败" in events[-1]["message"]
    step = events[-2]
    assert step["ok"] is False and step["share_code"] == "code1" and step["count"] == 2
    rows = conn.execute("SELECT share_code, receive_code, share_state_text FROM shares").fetchall()
    assert [tuple(r) for r in rows] == [("code1", "sys0", "")]  # 提取码还是 115 生成的；状态未知，等刷新
    assert conn.execute("SELECT COUNT(*) FROM share_items").fetchone()[0] == 2


def test_share_stream_requires_nothing_when_nothing_finished(conn, no_sleep):
    client = Fake115({(12, 1): page([]), (11, 1): page([])})
    events = list(services.share_stream(conn, client))
    assert [e["type"] for e in events][-2:] == ["start", "done"]
    assert events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0}


def test_share_single_stream_creates_one_share_per_torrent(conn, no_sleep):
    """逐个单独分享：每个种子各建一个分享（一次只发一个下载结果 id），用库里记的 id，不拉任务列表。"""
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(h, fid=f"f{i}", add_time=1700000000 + i) for i, h in enumerate(ids["ok"][:2])]
                    + [make_task(ids["sh"], fid="d0", add_time=1700000005)], 1)
    db.set_share_vio(conn, "old1", 1)  # sh 所在的批量分享含隐藏文件：正是要拆出来的
    sel = [ids["ok"][1], ids["sh"], ids["ok"][0], ids["ok"][0].upper()]
    events = list(services.share_single_stream(conn, client, sel, "1a2b"))
    assert [e["type"] for e in events] == ["progress", "start"] + ["progress", "step"] * 3 + ["done"]
    start = events[1]
    assert (start["total"], start["shares"], start["per_share"], start["excluded"]) == (3, 3, 1, {})
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["btih"], s["ok"], s["count"]) for s in steps] == [  # 按添加时间先后
        (ids["ok"][0], True, 1), (ids["ok"][1], True, 1), (ids["sh"], True, 1)]
    assert steps[0]["name"] == f"n_{ids['ok'][0][:6]}" and steps[0]["link"] == "https://115cdn.com/s/code1?password=1a2b"
    done = events[-1]
    assert done["summary"] == {"created": 3, "shared": 3, "failed": 0} and done["errors"] == []
    assert done["cancelled"] == ["old1"]  # sh 是 old1 里唯一的种子：拆走后 old1 被拆空 → 在 115 上取消
    assert [(s["share_code"], s["btih"]) for s in done["shares"]] == [("code1", ids["ok"][0]), ("code2", ids["ok"][1]), ("code3", ids["sh"])]
    assert client.sent == [["f0"], ["f1"], ["d0"]]
    assert not [c for c in client.calls if c[0] == "list_tasks"]
    items = dict(conn.execute("SELECT btih, share_code FROM share_items").fetchall())
    # sh 改记到新的单独分享；原分享 old1 的记录不变；已失效分享 old2 里的 inv 不受影响
    assert items == {ids["sh"]: "code3", ids["inv"]: "old2", ids["ok"][0]: "code1", ids["ok"][1]: "code2"}
    assert conn.execute("SELECT share_state, have_vio, receive_code FROM shares WHERE share_code = 'code1'").fetchone()[:] == (0, -1, "1a2b")
    assert conn.execute("SELECT have_vio FROM shares WHERE share_code = 'old1'").fetchone()[0] == 1
    # 现在它们都在有效分享里（标记未读）：再选它们单独分享会被跳过；ok[2] 库里还没有任务 → 待定
    plan = services.classify_singles(conn, ids["ok"] + [ids["sh"]])
    assert plan["targets"] == [] and plan["pending"] == [ids["ok"][2]]
    assert sorted(plan["excluded"]["shared"]) == sorted([ids["ok"][0], ids["ok"][1], ids["sh"]])


def test_rebuild_vio_share_creates_one_share_per_torrent(conn, no_sleep):
    """一键重建含隐藏文件的分享：里面每个种子各建一个单独分享并改记过去；没被标记的分享不动。"""
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(ids["ok"][0], fid="a0", add_time=1700000000), make_task(ids["sh"], fid="d0", add_time=1700000005)], 1)
    db.set_share_vio(conn, "old1", 1)  # 批量分享 old1 含隐藏文件：把 sh 和 ok[0] 拆出来
    db.upsert_share_items(conn, [{"btih": ids["ok"][0], "share_code": "old1", "cid": "a0", "name": "a"}], 1)
    db.upsert_shares(conn, [{"share_code": "solo1", "share_url": "https://115cdn.com/s/solo1", "share_state": 1, "created_at": 3}])
    db.upsert_share_items(conn, [{"btih": ids["ok"][1], "share_code": "solo1", "cid": "a1", "name": "b"}], 1)
    db.set_share_vio(conn, "solo1", 1)  # 只有 1 个种子还被标记：被隐藏的就是它自己，重建没用
    pv = services.preview_rebuild(conn)
    assert pv["shares"] == [{"share_code": "old1", "count": 2}] and (pv["selected"], pv["total"], pv["ready"]) == (2, 2, 2)
    assert services.preview_rebuild(conn, "old1")["total"] == 2
    assert services.preview_rebuild(conn, "old2")["shares"] == []  # old2 没被标记（已失效的由「创建分享」重新分批）
    assert services.preview_rebuild(conn, "solo1")["shares"] == []  # 单个种子的不重建
    events = list(services.rebuild_stream(conn, client, receive_code="1a2b"))
    steps = [e for e in events if e["type"] == "step"]
    assert [s["btih"] for s in steps] == [ids["ok"][0], ids["sh"]] and all(s["ok"] for s in steps)  # 按添加时间先后
    assert events[-1]["type"] == "done" and events[-1]["summary"] == {"created": 2, "shared": 2, "failed": 0}
    assert events[-1]["cancelled"] == ["old1"] and events[-1]["kept"] == []  # 种子都改记走了 → 在 115 上取消原分享
    assert ("share_cancel", "old1") in client.calls
    items = dict(conn.execute("SELECT btih, share_code FROM share_items").fetchall())
    assert items[ids["ok"][0]] == "code1" and items[ids["sh"]] == "code2" and items[ids["inv"]] == "old2"
    assert items[ids["ok"][1]] == "solo1"  # 单个种子的分享原样不动
    assert conn.execute("SELECT share_state, share_state_text, have_vio FROM shares WHERE share_code = 'old1'").fetchone()[:] \
        == (4, "已取消", 1)
    # old1 里的种子都改记走了：再重建没有可做的，也不碰 115
    n = len(client.calls)
    assert services.preview_rebuild(conn)["total"] == 0 and services.preview_rebuild(conn)["shares"] == []
    assert [e["type"] for e in services.rebuild_stream(conn, client)] == ["progress", "start", "done"]
    assert not [c for c in client.calls[n:] if c[0] in ("share_send", "share_cancel")]


def test_rebuild_keeps_origin_when_not_everything_moved(conn, no_sleep):
    """有种子重建失败时保留原分享并说明；剩下的种子用「创建分享」补上后原分享被拆空 → 那时才取消。
    取消失败只在事件里说明；登录失效直接抛出。"""
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(ids["ok"][0], fid="a0", add_time=1700000000), make_task(ids["sh"], fid="d0", add_time=1700000005)], 1)
    db.set_share_vio(conn, "old1", 1)
    db.upsert_share_items(conn, [{"btih": ids["ok"][0], "share_code": "old1", "cid": "a0", "name": "a"}], 1)
    real_send = client.share_send

    def flaky_send(fids):  # ok[0] 的分享被 115 拒绝
        if fids == ["a0"]:
            client.calls.append(("share_send", list(fids)))
            raise client115.ApiError115("share/send", "系统错误")
        return real_send(fids)
    client.share_send = flaky_send
    events = list(services.rebuild_stream(conn, client))
    assert events[-1]["summary"]["failed"] == 1 and events[-1]["cancelled"] == []
    assert events[-1]["kept"] == ["old1：还有 1 个种子未重建"] and ("share_cancel", "old1") not in client.calls
    # old1 只剩 1 个种子，不再走「逐个重建」；用行上的「创建分享」把它拆出来
    assert services.preview_rebuild(conn)["total"] == 0
    client.share_send = real_send
    client.fail["share_cancel"] = client115.ApiError115("share/updateshare", "系统错误")
    events = list(services.share_single_stream(conn, client, [ids["ok"][0]]))
    assert events[-1]["summary"] == {"created": 1, "shared": 1, "failed": 0}
    assert events[-1]["cancelled"] == [] and len(events[-1]["kept"]) == 1 and "取消失败" in events[-1]["kept"][0]
    assert conn.execute("SELECT share_state FROM shares WHERE share_code = 'old1'").fetchone()[0] == 1  # 库里不变
    # 中止（登录失效）时不取消
    client.fail["share_cancel"] = client115.LoginExpired("share/updateshare", "Cookie 已失效")
    db.upsert_share_items(conn, [{"btih": ids["ok"][0], "share_code": "old1", "cid": "a0", "name": "a"}], 1)
    with pytest.raises(client115.LoginExpired):
        list(services.share_single_stream(conn, client, [ids["ok"][0]]))


def test_share_single_preview_only_reads_db_and_stream_resolves_pending(conn, no_sleep):
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(ids["ok"][0], fid="a0"), make_task(ids["inc"], fid="c0", percent=99),
                           make_task(ids["dl"], display="downloading", fid="b0"), make_task(ids["sh"], fid="d0")], 1)
    stale = make_task(ids["inv"], fid="e0")
    del stale["file_id"], stale["delete_file_id"]  # 老记录：已完成但没有下载结果 id
    db.upsert_tasks(conn, [stale], 1)
    # a2 在正常的分享里（不单独分享）；sh 所在分享含隐藏文件（要拆出来）
    db.upsert_shares(conn, [{"share_code": "old3", "share_url": "https://115cdn.com/s/old3", "share_state": 1,
                             "share_state_text": "正常", "created_at": 3}], created_at=3)
    db.upsert_share_items(conn, [{"btih": ids["ok"][2], "share_code": "old3", "cid": "x", "name": "x"}], 1)
    db.set_share_vio(conn, "old3", 0)
    db.set_share_vio(conn, "old1", 1)
    sel = [ids["ok"][0], ids["ok"][2], ids["sh"], ids["inv"], ids["inc"], ids["dl"], "0" * 40, ids["ok"][0].upper()]
    pv = services.preview_single(conn, sel)
    assert pv == {"selected": 7, "total": 3, "ready": 2, "pending": 1,
                  "excluded": {"unknown": 1, "shared": 1, "unfinished": 2}, "quota": {"limit": 100, "used": 0, "left": 100}}
    assert not client.calls  # 预演只看库
    events = list(services.share_single_stream(conn, client, sel, "1a2b"))
    progress = [e["message"] for e in events if e["type"] == "progress"]
    assert progress[:2] == ["解析选中的种子…", "正在拉取 115 任务列表补下载结果 id（1 个种子）…"]
    start = events[2]
    assert (start["type"], start["total"], start["excluded"]) == ("start", 3, {"unknown": 1, "shared": 1, "unfinished": 2})
    assert [s["btih"] for s in events if s["type"] == "step"] == [ids["ok"][0], ids["sh"], ids["inv"]]
    assert client.sent == [["a0"], ["d0"], ["e0"]]
    assert conn.execute("SELECT file_id FROM tasks WHERE info_hash = ?", (ids["inv"],)).fetchone()[0] == "e0"
    assert conn.execute("SELECT share_code FROM share_items WHERE btih = ?", (ids["inv"],)).fetchone()[0] == "code3"
    assert conn.execute("SELECT share_code FROM share_items WHERE btih = ?", (ids["ok"][2],)).fetchone()[0] == "old3"


def test_share_single_skips_tasks_without_result_id_or_task(conn, no_sleep):
    ids, client = share_setup(conn)
    client.pages = {(12, 1): page([]), (11, 1): page([make_task(ids["ok"][0])])}  # 已完成，但记录里没有下载结果 id
    db.upsert_tasks(conn, [make_task(ids["ok"][0])], 1)
    events = list(services.share_single_stream(conn, client, [ids["ok"][0], ids["ok"][1]]))
    assert events[2]["type"] == "start" and events[2]["total"] == 0
    assert events[2]["excluded"] == {"notask": 1, "nofid": 1}
    assert events[-1]["type"] == "done" and events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0}
    assert not client.sent


def test_share_single_continues_after_rejection_and_stops_at_budget(conn, no_sleep, monkeypatch):
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(h, fid=f"f{i}", add_time=1700000000 + i) for i, h in enumerate(ids["ok"])], 1)
    real = client.share_send

    def send(fids):
        if fids == ["f1"]:
            raise client115.ApiError115("share/send", "文件不存在")
        return real(fids)
    client.share_send = send
    events = list(services.share_single_stream(conn, client, ids["ok"], "1a2b"))
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["ok"], s["btih"]) for s in steps] == [(True, ids["ok"][0]), (False, ids["ok"][1]), (True, ids["ok"][2])]
    assert "115 拒绝了这个种子的分享：文件不存在" in steps[1]["message"]
    done = events[-1]
    assert done["type"] == "done" and done["summary"] == {"created": 2, "shared": 2, "failed": 1}
    assert done["errors"] == [f"n_{ids['ok'][1][:6]}：115 拒绝了这个种子的分享：文件不存在"]
    assert conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0] == 4  # old1、old2 + 2 个新的
    # 失败次数超过上限就中止，带上已完成的部分
    monkeypatch.setattr(config, "SHARE_MAX_ERRORS", 1)
    conn.execute("DELETE FROM share_items WHERE btih IN (?, ?)", (ids["ok"][0], ids["ok"][2]))
    client.fail["share_send"] = client115.ApiError115("share/send", "系统错误")
    events = list(services.share_single_stream(conn, client, ids["ok"][:2]))
    assert [e["ok"] for e in events if e["type"] == "step"] == [False, False]
    assert events[-1]["type"] == "error" and "已失败 2 次，已中止" in events[-1]["message"]
    assert events[-1]["summary"]["failed"] == 2


def test_share_single_stops_at_first_share_restricted(conn, no_sleep):
    """账号被限制分享是账号级的：第一个被拒就中止并说明剩下多少个没处理，不等失败次数达到上限。"""
    restricted = "你已被限制分享，如有疑问请联系客服"
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(h, fid=f"f{i}", add_time=1700000000 + i) for i, h in enumerate(ids["ok"])], 1)
    client.fail["share_send"] = client115.ShareRestricted("share/send", restricted)
    events = list(services.share_single_stream(conn, client, ids["ok"]))
    steps = [e for e in events if e["type"] == "step"]
    assert [(s["ok"], s["btih"]) for s in steps] == [(False, ids["ok"][0])]
    assert steps[0]["message"] == f"115 已限制此账号的分享（{restricted}）"
    err = events[-1]
    assert err["type"] == "error"
    assert err["message"] == "115 已限制此账号的分享，已中止，其余 2 个种子未处理；请稍后再试，仍不行就联系 115 客服"
    assert err["summary"] == {"created": 0, "shared": 0, "failed": 1}
    assert err["errors"] == [f"n_{ids['ok'][0][:6]}：115 已限制此账号的分享（{restricted}）"]
    assert len([c for c in client.calls if c[0] == "share_send"]) == 1  # 只试了第 1 个
    assert not [c for c in client.calls if c[0] == "share_cancel"]
    assert conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0] == 2  # 只有原来的 old1、old2
    # 选中的最后一个才被拒：没有剩余的就不说「其余 N 个」
    events = list(services.share_single_stream(conn, client, [ids["ok"][2]]))
    assert events[-1]["message"] == "115 已限制此账号的分享，已中止；请稍后再试，仍不行就联系 115 客服"


def test_rebuild_keeps_origin_when_share_restricted(conn, no_sleep):
    """逐个重建时账号被限制分享：第一个就中止，原分享保留（不取消），种子还记在它下面。"""
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(ids["ok"][0], fid="a0", add_time=1700000000), make_task(ids["sh"], fid="d0", add_time=1700000005)], 1)
    db.set_share_vio(conn, "old1", 1)
    db.upsert_share_items(conn, [{"btih": ids["ok"][0], "share_code": "old1", "cid": "a0", "name": "a"}], 1)
    client.fail["share_send"] = client115.ShareRestricted("share/send", "你已被限制分享，如有疑问请联系客服")
    events = list(services.rebuild_stream(conn, client))
    assert events[-1]["type"] == "error" and "其余 1 个种子未处理" in events[-1]["message"]
    assert ("share_cancel", "old1") not in client.calls
    items = dict(conn.execute("SELECT btih, share_code FROM share_items").fetchall())
    assert items[ids["ok"][0]] == "old1" and items[ids["sh"]] == "old1"


def _fake_share_clock(monkeypatch) -> list[float]:
    """SHARE_DELAY 设为 10 秒；sleep 不真等、只记录秒数（假时钟随之前进）。返回记录到的秒数。"""
    clock, sleeps = [1000.0], []
    monkeypatch.setattr(services, "_last_share_send", 0.0)
    monkeypatch.setattr(config, "SHARE_DELAY", 10)
    monkeypatch.setattr(services.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(services.time, "sleep", lambda s: (sleeps.append(s), clock.__setitem__(0, clock[0] + s)))
    return sleeps


def test_share_single_sends_are_paced(conn, no_sleep, monkeypatch):
    """两次 share/send 之间至少隔 SHARE_DELAY 秒：第一次不用等；进度行标出要等多久。"""
    sleeps = _fake_share_clock(monkeypatch)
    ids, client = simple_share_setup(conn)
    events = list(services.share_single_stream(conn, client, ids[:3]))
    assert [s for s in sleeps if s] == [10, 10] and len(client.sent) == 3
    progress = [e["message"] for e in events if e["type"] == "progress"]
    assert progress[-2:] == [f"(2/3) n_{ids[1][:6]}（10 秒后创建）", f"(3/3) n_{ids[2][:6]}（10 秒后创建）"]
    assert events[-1]["type"] == "done" and "notice" not in events[-1]


def test_share_batch_sends_are_paced_including_split_retries(conn, no_sleep, monkeypatch):
    """批量创建同样每次 send 前等够；整批被拒后拆分重试的几次也算。"""
    sleeps = _fake_share_clock(monkeypatch)
    _, client = simple_share_setup(conn)
    real = client.share_send

    def send(file_ids):  # 整批超限 → 拆成 2 + 3
        if len(file_ids) > 3:
            raise client115.ApiError115("share/send", "分享的文件数量超过上限")
        return real(file_ids)
    client.share_send = send
    events = list(services.share_stream(conn, client, per_share=5))
    assert [s for s in sleeps if s] == [10, 10]  # 3 次 send，中间等 2 次
    assert events[-1]["summary"] == {"created": 2, "shared": 5, "failed": 0}
    # 第一次 send 不用等，进度行不标
    assert [e["message"] for e in events if e["type"] == "progress"][-1] == "创建第 1/1 个分享（5 个种子）…"


def test_share_quota_counts_only_shares_created_today(conn, monkeypatch):
    """额度按本地日期算：今天 0 点起建的（只数本工具的 shares 表）。"""
    midnight = int(time.mktime((2026, 6, 15, 0, 0, 0, 0, 0, -1)))
    noon = midnight + 12 * 3600
    db.upsert_shares(conn, [{"share_code": c, "share_url": f"https://115cdn.com/s/{c}", "created_at": at}
                            for c, at in (("y", midnight - 1), ("m", midnight), ("n", noon))])
    assert services.share_quota(conn, noon) == {"limit": 100, "used": 2, "left": 98}  # 昨天 23:59:59 建的不算
    monkeypatch.setattr(config, "SHARE_DAILY_LIMIT", 2)
    assert services.share_quota(conn, noon) == {"limit": 2, "used": 2, "left": 0}


def test_share_single_stops_at_daily_quota(conn, no_sleep, monkeypatch):
    """今天的额度用完：发 share/send 之前就停下，done 事件带 notice 说明还剩多少没处理；之后再跑接着建。"""
    ids, client = simple_share_setup(conn, 5)
    monkeypatch.setattr(config, "SHARE_DAILY_LIMIT", 3)
    events = list(services.share_single_stream(conn, client, ids))
    done = events[-1]
    assert done["type"] == "done" and done["summary"] == {"created": 3, "shared": 3, "failed": 0}
    assert done["notice"] == "今天建的分享已到上限（每天 3 个），已停止，其余 2 个种子未处理；明天再继续"
    assert len(client.sent) == 3  # 第 4 个没有发 share/send
    assert services.share_quota(conn) == {"limit": 3, "used": 3, "left": 0}
    assert services.preview_single(conn, ids)["quota"]["left"] == 0
    # 额度已用完时再跑：一个都不发，直接说明
    events = list(services.share_single_stream(conn, client, ids[3:]))
    assert events[-1]["type"] == "done" and events[-1]["summary"]["created"] == 0 and len(client.sent) == 3
    assert events[-1]["notice"].endswith("其余 2 个种子未处理；明天再继续")
    # 第二天额度重置：剩下的照常建
    monkeypatch.setattr(services, "shares_today", lambda c, now=None: 0)
    events = list(services.share_single_stream(conn, client, ids[3:]))
    assert events[-1]["summary"] == {"created": 2, "shared": 2, "failed": 0} and "notice" not in events[-1]
    assert len(client.sent) == 5


def test_rebuild_at_daily_quota_cancels_emptied_origins_and_keeps_the_rest(conn, no_sleep, monkeypatch):
    """逐个重建时额度用完：已经拆空的原分享照样取消，还剩种子的保留并说明；没处理的明天继续。"""
    ids, client = share_setup(conn)
    rows = [(ids["ok"][0], "a0", 1700000000), (ids["sh"], "d0", 1700000001),
            (ids["ok"][1], "a1", 1700000002), (ids["ok"][2], "a2", 1700000003)]
    db.upsert_tasks(conn, [make_task(h, fid=f, add_time=t) for h, f, t in rows], 1)
    db.upsert_share_items(conn, [{"btih": ids["ok"][0], "share_code": "old1", "cid": "a0", "name": "a"}], 1)
    db.set_share_vio(conn, "old1", 1)  # old1：ok[0] + sh
    db.upsert_shares(conn, [{"share_code": "old3", "share_url": "https://115cdn.com/s/old3", "share_state": 1,
                             "created_at": 3}], created_at=3)
    db.upsert_share_items(conn, [{"btih": ids["ok"][1], "share_code": "old3", "cid": "a1", "name": "b"},
                                 {"btih": ids["ok"][2], "share_code": "old3", "cid": "a2", "name": "c"}], 1)
    db.set_share_vio(conn, "old3", 1)
    monkeypatch.setattr(config, "SHARE_DAILY_LIMIT", 2)
    events = list(services.rebuild_stream(conn, client))
    done = events[-1]
    assert done["type"] == "done" and done["summary"] == {"created": 2, "shared": 2, "failed": 0}
    assert done["notice"].endswith("其余 2 个种子未处理；明天再继续")
    assert done["cancelled"] == ["old1"] and done["kept"] == ["old3：还有 2 个种子未重建"]
    items = dict(conn.execute("SELECT btih, share_code FROM share_items").fetchall())
    assert items[ids["ok"][1]] == "old3" and items[ids["ok"][2]] == "old3" and len(client.sent) == 2


def test_share_stream_stops_at_daily_quota(conn, no_sleep, monkeypatch):
    """批量创建：额度刚好用完时正常结束；预演里带今天的额度。"""
    _, client = simple_share_setup(conn, 10)
    monkeypatch.setattr(config, "SHARE_DAILY_LIMIT", 2)
    events = list(services.share_stream(conn, client, per_share=5))  # 2 批
    assert events[-1]["type"] == "done" and events[-1]["summary"] == {"created": 2, "shared": 10, "failed": 0}
    assert "notice" not in events[-1]
    assert services.share_preview(conn, client, per_share=5)["quota"] == {"limit": 2, "used": 2, "left": 0}


def test_share_stream_quota_runs_out_mid_split(conn, no_sleep, monkeypatch):
    """批量创建拆分到一半额度用完：已建的保留，没处理的按种子数说明。"""
    _, client = simple_share_setup(conn)
    real = client.share_send

    def send(file_ids):  # 整批超限 → 拆成 2 + 3
        if len(file_ids) > 3:
            raise client115.ApiError115("share/send", "分享的文件数量超过上限")
        return real(file_ids)
    client.share_send = send
    monkeypatch.setattr(config, "SHARE_DAILY_LIMIT", 1)
    events = list(services.share_stream(conn, client, per_share=5))
    done = events[-1]
    assert [e["type"] for e in events][-2:] == ["progress", "done"]  # 建成的那个没来得及发 step 事件
    assert done["summary"] == {"created": 1, "shared": 2, "failed": 0} and len(done["shares"]) == 1
    assert done["notice"] == "今天建的分享已到上限（每天 1 个），已停止，其余 3 个种子未处理；明天再继续"
    assert client.sent == [["a0", "a1"]]  # 拆出来的 3 个没有发 share/send


def test_share_single_config_failure_aborts_and_login_expired_raises(conn, no_sleep):
    ids, client = share_setup(conn)
    db.upsert_tasks(conn, [make_task(h, fid=f"f{i}") for i, h in enumerate(ids["ok"][:2])], 1)
    client.fail["share_update"] = client115.ApiError115("share/updateshare", "系统错误")
    events = list(services.share_single_stream(conn, client, ids["ok"][:2], "1a2b"))
    step = [e for e in events if e["type"] == "step"][0]
    assert step["ok"] is False and "已创建，但设置为长期 / 提取码失败" in step["message"]
    assert events[-1]["type"] == "error" and events[-1]["summary"]["created"] == 1
    assert len(client.sent) == 1  # 中止，不再建第二个；建成的那个已入库
    assert conn.execute("SELECT share_code FROM share_items WHERE btih = ?", (ids["ok"][0],)).fetchone()[0] == "code1"
    del client.fail["share_update"]
    client.fail["share_send"] = client115.LoginExpired("share/send", "Cookie 已失效")
    with pytest.raises(client115.LoginExpired):
        list(services.share_single_stream(conn, client, [ids["ok"][1]]))


def test_refresh_shares_updates_only_own_shares_and_reads_vio_flag(conn):
    db.upsert_shares(conn, [
        {"share_code": "mine1", "share_url": "https://115cdn.com/s/mine1", "receive_code": "1a2b",
         "share_state": 0, "share_state_text": "处理中", "created_at": 1},
        {"share_code": "mine2", "share_url": "https://115cdn.com/s/mine2", "receive_code": "1a2b",
         "share_state": 0, "share_state_text": "处理中", "created_at": 2}], created_at=1)
    # 列表条目只在含对匿名访客隐藏的文件时带 have_vio_file=1；personal 是用户的个人分享，不入库
    client = Fake115(remote=[
        {"share_code": "mine1", "share_url": "https://115cdn.com/s/mine1", "receive_code": "1a2b",
         "share_duration": "-1", "share_ex_time": "-1", "share_state": 1, "share_state_text": "正常",
         "folder_count": "3", "file_size": 123, "create_time": 1700000000, "have_vio_file": 1},
        {"share_code": "personal", "share_url": "https://115cdn.com/s/personal", "receive_code": "9999",
         "share_state": 1, "share_state_text": "正常"},
    ])
    r = services.refresh_shares(conn, client)
    assert r == {"total": 2, "updated": 1, "missing": 1, "vio": 1}
    rows = {r[0]: (r[1], r[2], r[3], r[4]) for r in conn.execute(
        "SELECT share_code, share_state, share_state_text, created_at, have_vio FROM shares")}
    # mine2 在 115 上找不到，保持原状（标记也还是 -1 未读取）
    assert rows == {"mine1": (1, "正常", 1, 1), "mine2": (0, "处理中", 2, -1)}
    assert conn.execute("SELECT folder_count, checked_at FROM shares WHERE share_code = 'mine1'").fetchone()[0] == 3
    assert conn.execute("SELECT checked_at FROM shares WHERE share_code = 'mine1'").fetchone()[0] > 0
    # 只拉列表：状态和标记都从列表里取，不逐个查询（share/snap 连续几十次会被 115 限流）
    assert client.calls == [("share_list", 0)]
    # 标记跟着列表变：分享不再含隐藏文件、又被取消了 → 0 / 已取消
    del client.remote[0]["have_vio_file"]
    client.remote[0].update(share_state=4, share_state_text="已取消")
    assert services.refresh_shares(conn, client)["vio"] == 0
    assert conn.execute("SELECT share_state, have_vio FROM shares WHERE share_code = 'mine1'").fetchone()[:] == (4, 0)
    # 分享超过一页（500 条）时接着翻页
    client.remote = [{"share_code": f"p{i}", "share_state": 1} for i in range(1000)] + [
        {"share_code": "mine1", "share_state": 1, "have_vio_file": 1}]
    n = len(client.calls)
    assert services.refresh_shares(conn, client) == {"total": 1001, "updated": 1, "missing": 1, "vio": 1}
    assert [c for c in client.calls[n:]] == [("share_list", 0), ("share_list", 500), ("share_list", 1000)]
    assert conn.execute("SELECT have_vio FROM shares WHERE share_code = 'mine1'").fetchone()[0] == 1
    # 登录失效：直接抛出
    client.fail["share_list"] = client115.LoginExpired("share/slist", "Cookie 已失效")
    with pytest.raises(client115.LoginExpired):
        services.refresh_shares(conn, client)
    # 库里没有分享记录时不请求 115
    conn.execute("DELETE FROM shares")
    n = len(client.calls)
    assert services.refresh_shares(conn, client) == {"total": 0, "updated": 0, "missing": 0, "vio": 0}
    assert len(client.calls) == n


def test_share_link():
    assert services.share_link("https://115cdn.com/s/abc", "1a2b") == "https://115cdn.com/s/abc?password=1a2b"
    assert services.share_link("https://115cdn.com/s/abc", "") == "https://115cdn.com/s/abc"
