"""services：115 同步（过滤/早停/清理）、分类、分批提交事件流。"""

from __future__ import annotations

import json

import pytest

from app import client115, db, services
from tests.conftest import Fake115, hashes, make_task, make_torrent


def page(tasks, count=None, page_count=None, quota=100):
    return {"state": True, "tasks": tasks, "count": count if count is not None else len(tasks),
            "page_count": page_count if page_count is not None else 1, "quota": quota, "total": 2000}


def test_sync_115_keeps_only_focus_and_stops_early(conn, no_sleep):
    focus = hashes(5)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    sa1 = [make_task(h, display="failed") for h in focus[:3]]
    other = [make_task(h) for h in hashes(4, prefix="f")]
    client = Fake115({1: page(sa1, count=1000, page_count=2), 2: page(other, count=1000, page_count=2)})
    r = services.sync_115(conn, client, 500, 3, auto=False)
    assert r["tasks_kept"] == 3 and r["stopped_by"] == "early" and r["pages_fetched"] == 2
    assert r["quota"] == 100 and r["hint"] == ""
    assert db.tasks_count(conn) == 3
    assert [c[1] for c in client.calls if c[0] == "list_tasks"] == [1, 2]
    assert db.meta_get_json(conn, "115_meta")["quota"] == 100


def test_sync_115_cap_reports_hint_and_keeps_stale(conn, no_sleep):
    focus = hashes(3)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    db.upsert_tasks(conn, [make_task(focus[2], display="failed")], 0)  # 旧任务，本次不会被拉到
    client = Fake115({1: page([make_task(h, display="finished") for h in focus[:2]], count=1000, page_count=50)})
    r = services.sync_115(conn, client, 500, 1, auto=False)
    assert r["stopped_by"] == "cap" and "上限 1 页" in r["hint"]
    assert db.tasks_count(conn) == 3  # 覆盖不完整，不删除旧任务
    assert r["pages_fetched"] == 1


def test_sync_115_full_coverage_removes_missing_tasks(conn, no_sleep):
    focus = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    db.upsert_tasks(conn, [make_task(focus[1], display="failed")], 0)
    client = Fake115({1: page([make_task(focus[0], display="finished")], count=1000, page_count=50)})
    r = services.sync_115(conn, client, 500, 3, auto=True)
    assert r["stopped_by"] == "early" and r["tasks_removed"] == 1
    assert [row[0] for row in conn.execute("SELECT info_hash FROM tasks")] == [focus[0]]


def test_sync_115_auto_ignores_max_pages(conn, no_sleep):
    focus = hashes(2)
    db.replace_torrents(conn, [make_torrent(h) for h in focus], 1)
    client = Fake115({1: page([make_task(focus[0])], count=1000, page_count=50), 2: page([make_task(focus[1])], count=1000, page_count=50)})
    r = services.sync_115(conn, client, 500, 1, auto=True)
    assert r["pages_fetched"] == 3 and r["stopped_by"] == "early"  # 第 3 页为空 → 早停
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
    client = Fake115({1: page([make_task(h) for h in new[:2] + retry], count=3000, page_count=6)})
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
    list_calls = [c[1] for c in client.calls if c[0] == "list_tasks"]
    assert list_calls == [1, 2]  # 提交后自动模式刷新：第 1 页取到任务，第 2 页为空则停
    done = events[-1]
    assert done["summary"] == {"added": 120, "retried": 3, "delete_failed": 0, "add_failed": 0}
    assert done["sync"]["tasks_kept"] == 5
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


def test_exclusive_lock_rejects_concurrent_run(conn):
    with services.exclusive():
        with pytest.raises(services.Busy):
            services.sync_115(conn, Fake115(), 500, 3, True)
        with pytest.raises(services.Busy):
            list(services.submit_stream(conn, Fake115(), ["a" * 40], "1"))
