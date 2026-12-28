"""services：115 同步（过滤/早停/清理）、分类、分批提交事件流。"""

from __future__ import annotations

import json

import pytest

from app import client115, config, db, services
from tests.conftest import Fake115, entry, hashes, make_task, make_torrent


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
    assert list_calls == [(1, 12), (1, 9), (1, 11)]  # 提交后按状态刷新，刚提交的都在下载中列表里找到
    done = events[-1]
    assert done["summary"] == {"added": 120, "retried": 3, "delete_failed": 0, "add_failed": 0}
    assert done["sync"]["tasks_kept"] == 5
    # 结束事件带逐条结果：前端据此把成功的从选中里移除
    assert sorted(done["ok"]) == sorted(new + retry) and done["failed"] == []
    logs = conn.execute("SELECT kind, step, ok FROM action_logs").fetchall()
    assert len(logs) == 2 * 3 + 120 and all(r["ok"] == 1 for r in logs)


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
            list(services.share_stream(conn, Fake115(), "1"))


# ---- 链接分享 ----

def share_setup(conn):
    """分享目录里：3 个可分享、1 个下载中、1 个不完整、1 个已在有效分享里、1 个所在分享已失效、
    1 个个人下载、1 个不在任务列表；目录外还有 1 个已完成 100% 的种子。"""
    ok = hashes(3, prefix="a")
    dl, inc, sh, inv, out, personal = "b" * 40, "c" * 40, "d" * 40, "e" * 40, "f" * 40, "9" * 40
    db.replace_torrents(conn, [make_torrent(h) for h in ok + [dl, inc, sh, inv, out]], 1)
    db.upsert_shares(conn, [
        {"share_code": "old1", "share_url": "https://115cdn.com/s/old1", "receive_code": "1111",
         "share_state": 1, "share_state_text": "正常", "created_at": 1},
        {"share_code": "old2", "share_url": "https://115cdn.com/s/old2", "receive_code": "2222",
         "share_state": 4, "share_state_text": "已取消", "created_at": 2}], created_at=1)
    db.upsert_share_items(conn, [{"btih": sh, "share_code": "old1", "cid": "d0", "name": "d"},
                                 {"btih": inv, "share_code": "old2", "cid": "e0", "name": "e"}], 1)
    finished = [make_task(ok[i], fid=f"a{i}", add_time=1700000000 + i) for i in range(3)] + [
        make_task(inc, fid="c0", percent=99), make_task(sh, fid="d0"), make_task(inv, fid="e0", add_time=1700000010),
        make_task(out, fid="f0"), make_task(personal, fid="90")]
    client = Fake115({
        (12, 1): page([make_task(dl, display="downloading", fid="b0")], count=1, page_count=1),
        (11, 1): page(finished, count=len(finished), page_count=1),
    }, dir_items=[entry(f"a{i}") for i in range(3)] + [entry(x) for x in ("b0", "c0", "d0", "e0", "90", "zz")])
    return {"ok": ok, "dl": dl, "inc": inc, "sh": sh, "inv": inv, "out": out}, client


def test_share_preview_classifies_and_writes_nothing_to_115(conn, no_sleep):
    ids, client = share_setup(conn)
    pv = services.share_preview(conn, client, "100", per_share=3)
    assert pv["wp_path_id"] == "100" and pv["dir_count"] == 9 and pv["pages"] == 2
    # 3 个可分享 + 所在分享已失效的 e（可重新分享）
    assert pv["total"] == 4 and pv["batches"] == [3, 1]
    assert pv["excluded"] == {"shared": 1, "active": 1, "incomplete": 1, "not_saveanna": 1, "unknown": 1}
    assert pv["elsewhere"] == 1
    assert not client.sent  # 预演不创建分享
    # 顺带把拉到的 SaveAnna 任务状态入库（下载中 1 条 + 成功 5 条），个人下载不入库
    rows = {r[0] for r in conn.execute("SELECT info_hash FROM tasks")}
    assert rows == set(ids["ok"]) | {ids["dl"], ids["inc"], ids["sh"], ids["inv"], ids["out"]}


def test_share_stream_batches_records_and_events(conn, no_sleep):
    ids, client = share_setup(conn)
    events = list(services.share_stream(conn, client, "100", receive_code="1a2b", per_share=3))
    kinds = [e["type"] for e in events]
    assert kinds[0] == "progress" and "start" in kinds and kinds[-1] == "done"
    start = next(e for e in events if e["type"] == "start")
    assert (start["total"], start["shares"], start["per_share"], start["excluded"]["shared"], start["elsewhere"]) == (4, 2, 3, 1, 1)
    steps = [e for e in events if e["type"] == "step"]
    assert [s["count"] for s in steps] == [3, 1] and all(s["ok"] for s in steps)
    assert steps[0]["link"] == "https://115cdn.com/s/code1?password=1a2b" and steps[0]["state_text"] == "处理中"
    # 按添加时间先后分批：先下载的 a0/a1/a2 一个分享，e 单独一个
    assert client.sent == [["a0", "a1", "a2"], ["e0"]]
    assert [(c[1], c[2], c[3]) for c in client.calls if c[0] == "share_update"] == [("code1", "1a2b", -1), ("code2", "1a2b", -1)]
    # 每个分享创建后回读一次实际状态
    assert [c[1] for c in client.calls if c[0] == "share_info"] == ["code1", "code2"]
    done = events[-1]
    assert done["summary"] == {"created": 2, "shared": 4, "failed": 0} and done["errors"] == []
    assert [(s["share_code"], s["count"]) for s in done["shares"]] == [("code1", 3), ("code2", 1)]
    rows = conn.execute("SELECT share_code, receive_code, share_state, share_state_text, wp_path_id, created_at "
                        "FROM shares WHERE share_code LIKE 'code%' ORDER BY share_code").fetchall()
    assert [(r[0], r[1], r[2], r[3], r[4]) for r in rows] == [("code1", "1a2b", 0, "处理中", "100"), ("code2", "1a2b", 0, "处理中", "100")]
    assert all(r[5] > 0 for r in rows)
    items = {r[0]: r[1] for r in conn.execute("SELECT btih, share_code FROM share_items")}
    assert items == {ids["ok"][0]: "code1", ids["ok"][1]: "code1", ids["ok"][2]: "code1",
                     ids["sh"]: "old1", ids["inv"]: "code2"}  # e 的记录从已失效的 old2 改到新的 code2
    # 再跑一次：都已在有效分享里，没有可分享的
    events = list(services.share_stream(conn, client, "100"))
    assert events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0} and len(client.sent) == 2


def simple_share_setup(conn, n=5):
    ids = hashes(n, prefix="a")
    db.replace_torrents(conn, [make_torrent(h) for h in ids], 1)
    tasks = [make_task(h, fid=f"a{i}") for i, h in enumerate(ids)]
    return ids, Fake115({(12, 1): page([]), (11, 1): page(tasks)}, dir_items=[entry(f"a{i}") for i in range(n)])


def test_share_stream_splits_batch_on_file_limit(conn, no_sleep):
    """整批因文件数超限被拒 → 对半拆分后重试。"""
    _, client = simple_share_setup(conn)
    real = client.share_send

    def send(file_ids):
        if len(file_ids) > 2:
            raise client115.ApiError115("share/send", "分享的文件数量超过上限")
        return real(file_ids)
    client.share_send = send
    events = list(services.share_stream(conn, client, "100", per_share=5))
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
    events = list(services.share_stream(conn, client, "100", per_share=1))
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
    events = list(services.share_stream(conn, client, "100", per_share=4))
    done = events[-1]
    assert done["type"] == "done" and done["summary"] == {"created": 2, "shared": 3, "failed": 1}
    assert client.sent == [["a0", "a1"], ["a3"]]


def test_share_stream_aborts_when_failures_exceed_budget(conn, no_sleep, monkeypatch):
    """全局性错误（次数上限、系统错误 ...）：拆分后仍然失败，达到 SHARE_MAX_ERRORS 就中止。"""
    _, client = simple_share_setup(conn)
    client.fail["share_send"] = client115.ApiError115("share/send", "系统繁忙")
    monkeypatch.setattr(config, "SHARE_MAX_ERRORS", 2)
    events = list(services.share_stream(conn, client, "100", per_share=5))
    assert events[-1]["type"] == "error" and "已失败 3 次" in events[-1]["message"] and "系统繁忙" in events[-1]["message"]
    assert events[-2]["ok"] is False and events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0}
    assert conn.execute("SELECT COUNT(*) FROM shares").fetchone()[0] == 0
    # 预算之内：拆到单个后每个都失败，照样跑完并逐个记录
    monkeypatch.setattr(config, "SHARE_MAX_ERRORS", 30)
    events = list(services.share_stream(conn, client, "100", per_share=5))
    assert events[-1]["type"] == "done" and events[-1]["summary"]["failed"] == 5 and len(events[-1]["errors"]) == 5
    # 登录失效：立即中止，不拆分
    client.fail["share_send"] = client115.LoginExpired("share/send", "Cookie 已失效")
    events = list(services.share_stream(conn, client, "100"))
    assert events[-1]["type"] == "error" and "Cookie" in events[-1]["message"]
    # 三次运行的 share_send 调用数：预算 2 时 3 次（5 → 2 → 1）；预算 30 时 5 个种子完全拆开共 9 次；登录失效 1 次
    assert len([c for c in client.calls if c[0] == "share_send"]) == 3 + 9 + 1


def test_share_stream_config_failure_keeps_created_share(conn, no_sleep):
    """分享建成了但设置长期 / 提取码失败：照样入库并中止，提示去 115 网页调整。"""
    _, client = simple_share_setup(conn, 2)
    client.fail["share_update"] = client115.ApiError115("share/updateshare", "提取码不合法")
    events = list(services.share_stream(conn, client, "100", receive_code="!!!!"))
    assert events[-1]["type"] == "error" and "已创建，但设置为长期 / 提取码失败" in events[-1]["message"]
    step = events[-2]
    assert step["ok"] is False and step["share_code"] == "code1" and step["count"] == 2
    rows = conn.execute("SELECT share_code, receive_code FROM shares").fetchall()
    assert [tuple(r) for r in rows] == [("code1", "sys0")]  # 提取码还是 115 自动生成的
    assert conn.execute("SELECT COUNT(*) FROM share_items").fetchone()[0] == 2
    assert not any(c[0] == "share_info" for c in client.calls)


def test_share_stream_requires_nothing_when_dir_has_no_candidates(conn, no_sleep):
    client = Fake115({(12, 1): page([]), (11, 1): page([])}, dir_items=[entry("zz")])
    events = list(services.share_stream(conn, client, "100"))
    assert [e["type"] for e in events][-2:] == ["start", "done"]
    assert events[-1]["summary"] == {"created": 0, "shared": 0, "failed": 0}


def test_refresh_shares_updates_only_own_shares(conn):
    db.upsert_shares(conn, [
        {"share_code": "mine1", "share_url": "https://115cdn.com/s/mine1", "receive_code": "1a2b",
         "share_state": 0, "share_state_text": "处理中", "created_at": 1},
        {"share_code": "mine2", "share_url": "https://115cdn.com/s/mine2", "receive_code": "1a2b",
         "share_state": 0, "share_state_text": "处理中", "created_at": 2}], created_at=1)
    client = Fake115(remote=[
        {"share_code": "mine1", "share_url": "https://115cdn.com/s/mine1", "receive_code": "1a2b",
         "share_duration": "-1", "share_ex_time": "-1", "share_state": 1, "share_state_text": "正常",
         "folder_count": "3", "file_size": 123, "create_time": 1700000000},
        {"share_code": "personal", "share_url": "https://115cdn.com/s/personal", "receive_code": "9999",
         "share_state": 1, "share_state_text": "正常"},
    ])
    r = services.refresh_shares(conn, client)
    assert r == {"total": 2, "updated": 1, "missing": 1}
    rows = {r[0]: (r[1], r[2], r[3]) for r in conn.execute(
        "SELECT share_code, share_state, share_state_text, created_at FROM shares")}
    # personal 是用户的个人分享，不入库；mine2 在 115 上找不到，保持原状
    assert rows == {"mine1": (1, "正常", 1), "mine2": (0, "处理中", 2)}
    assert conn.execute("SELECT folder_count, checked_at FROM shares WHERE share_code = 'mine1'").fetchone()[0] == 3
    assert conn.execute("SELECT checked_at FROM shares WHERE share_code = 'mine1'").fetchone()[0] > 0
    assert client.calls == [("share_list", 0)]
    # 库里没有分享记录时不请求 115
    conn.execute("DELETE FROM shares")
    assert services.refresh_shares(conn, client) == {"total": 0, "updated": 0, "missing": 0} and len(client.calls) == 1


def test_share_link():
    assert services.share_link("https://115cdn.com/s/abc", "1a2b") == "https://115cdn.com/s/abc?password=1a2b"
    assert services.share_link("https://115cdn.com/s/abc", "") == "https://115cdn.com/s/abc"
