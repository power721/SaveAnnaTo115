"""queries：筛选（健康度/领域/来源/115 状态/未保存/搜索）、分页、统计、导出。"""

from __future__ import annotations

from app import db, queries
from tests.conftest import hashes, make_task, make_torrent


def seed(conn):
    ids = hashes(6)
    db.replace_torrents(conn, [
        make_torrent(ids[0], danger="dead", domains=["literature", "comics"], source="scihub", name="annas_archive_a.torrent", seeders=0),
        make_torrent(ids[1], danger="dead", domains=["literature"], source="zlib", name="r_100%_libgen.torrent", claimed=True),
        make_torrent(ids[2], danger="critical", domains=["humanities"], source="scihub", name="zzz_collection.torrent", seeders=2, size_gb=50),
        make_torrent(ids[3], danger="critical", domains=["papers"], source="ia", name="annas_archive_b.torrent", seeders=1, size_gb=5),
        make_torrent(ids[4], danger="critical", domains=["papers"], source="ia", name="mid", seeders=2, size_gb=10, submitted=True),
        make_torrent(ids[5], danger="dead", domains=["other"], source="upload", name="odd_one.torrent"),
    ], 1)
    db.upsert_tasks(conn, [
        make_task(ids[0], display="failed"),
        make_task(ids[2], display="downloading", status=1),
        make_task(ids[3], display="finished"),
        make_task(ids[5], display="mystery"),
    ], 1)
    return ids


def test_filter_by_danger_source_domain(conn):
    ids = seed(conn)
    q = lambda **kw: [it["btih"] for it in queries.list_torrents(conn, queries.TorrentQuery(**kw, page_size=100))["items"]]
    assert q(danger="dead") == [ids[0], ids[1], ids[5]]
    assert q(danger="critical") == [ids[3], ids[2], ids[4]]  # 默认排序：做种数升序、大小降序
    assert q(source="ia") == [ids[3], ids[4]]
    assert q(domains=["literature"]) == [ids[0], ids[1]]
    assert q(domains=["comics"]) == [ids[0]]
    assert q(domains=["papers", "humanities"]) == [ids[3], ids[2], ids[4]]


def test_filter_by_115_status_and_unsaved_and_search(conn):
    ids = seed(conn)
    q = lambda **kw: [it["btih"] for it in queries.list_torrents(conn, queries.TorrentQuery(**kw, page_size=100))["items"]]
    assert q(status="none") == [ids[1], ids[4]]
    assert q(status="failed") == [ids[0]]
    assert q(status="active") == [ids[2]]
    assert q(status="finished") == [ids[3]]
    assert q(status="other") == [ids[5]]
    assert q(unsaved=True) == [ids[0], ids[5], ids[3], ids[2]]
    assert q(q="ANNAS") == [ids[0], ids[3]]
    assert q(q="100%") == [ids[1]]  # % 被转义，不当作通配符
    assert q(q="zzz_") == [ids[2]]
    assert q(q=ids[2][-6:]) == [ids[2]]  # 按哈希片段搜索


def test_pagination_and_sorts(conn):
    ids = seed(conn)
    # 默认排序：死种优先 → 做种数升序 → 大小降序 → btih
    assert [it["btih"] for it in queries.list_torrents(conn, queries.TorrentQuery(page_size=100))["items"]] == [ids[0], ids[1], ids[5], ids[3], ids[2], ids[4]]
    d = queries.list_torrents(conn, queries.TorrentQuery(page=1, page_size=4))
    assert d["total"] == 6 and len(d["items"]) == 4 and d["pages"] == 2
    d2 = queries.list_torrents(conn, queries.TorrentQuery(page=2, page_size=4))
    assert [it["btih"] for it in d2["items"]] == [ids[2], ids[4]]
    assert [it["btih"] for it in queries.list_torrents(conn, queries.TorrentQuery(sort="name"))["items"]] == [ids[0], ids[3], ids[4], ids[5], ids[1], ids[2]]
    assert [it["btih"] for it in queries.list_torrents(conn, queries.TorrentQuery(sort="size"))["items"]] == [ids[2], ids[4], ids[3], ids[0], ids[1], ids[5]]


def test_item_shape(conn):
    ids = seed(conn)
    it = queries.list_torrents(conn, queries.TorrentQuery(status="failed"))["items"][0]
    assert it["danger_label"] == "死种" and it["domains"] == ["literature", "comics"]
    assert it["task"]["percentDone"] == 0 and it["task"]["display_status"] == "failed" and it["status_group"] == "failed"
    assert it["magnet"].startswith("magnet:?xt=urn:btih:" + ids[0] + "&dn=annas_archive_a.torrent&tr=")
    none = queries.list_torrents(conn, queries.TorrentQuery(status="none"))["items"][1]
    assert none["btih"] == ids[4] and none["task"] is None and none["status_group"] == "none" and none["submitted"] is True


def test_stats(conn):
    seed(conn)
    s = queries.stats(conn)
    assert s["total"] == 6 and s["unsaved"] == 4 and s["claimable"] == 0 and s["share_vio"] == 0
    assert s["by_danger"] == {"dead": 3, "critical": 3}
    assert s["by_status"] == {"failed": 1, "downloading": 1, "finished": 1, "other": 1, "none": 2}


def share_one(conn, code, btih, state=1, vio=0, cid="c1"):
    """建一个只含一个种子的分享，并记下「含隐藏文件」标记。"""
    db.upsert_shares(conn, [{"share_code": code, "share_url": f"https://115cdn.com/s/{code}", "receive_code": "1a2b",
                             "share_state": state, "share_state_text": "正常" if state == 1 else "", "created_at": 10}],
                     created_at=10)
    db.upsert_share_items(conn, [{"btih": btih, "share_code": code, "cid": cid, "name": "x"}], 5)
    db.set_share_vio(conn, code, vio)


def test_incomplete_is_its_own_group_and_filter(conn):
    ids = seed(conn)
    # ids[3] 已完成 100% → finished；再加一条已完成但 99% → incomplete
    db.upsert_tasks(conn, [make_task(ids[1], display="finished", status=2) | {"percentDone": 99}], 2)
    q = lambda **kw: [(it["btih"], it["status_group"]) for it in queries.list_torrents(conn, queries.TorrentQuery(**kw, page_size=100))["items"]]
    assert q(status="incomplete") == [(ids[1], "incomplete")]
    assert q(status="finished") == [(ids[1], "incomplete"), (ids[3], "finished")]  # finished 仍包含 99% 的（死种优先排序）
    assert q(status="claimable") == []  # 已完成 100% 但还没分享 → 不可认领
    share_one(conn, "ok1", ids[3])
    assert q(status="claimable") == [(ids[3], "finished")]
    s = queries.stats(conn)
    assert s["by_status"]["incomplete"] == 1 and s["by_status"]["finished"] == 1 and s["claimable"] == 1
    assert "incomplete" in s["status_order"] and queries.STATUS_LABEL["incomplete"] == "不完整"


def test_claimable_requires_finished_100_and_clean_share(conn):
    ids = seed(conn)
    share_one(conn, "ok1", ids[3], state=1, vio=0)
    assert queries.torrent_ids(conn, queries.TorrentQuery(status="claimable")) == [ids[3]]
    # 分享含对匿名访客隐藏的文件（have_vio_file）→ 不可认领，计入「分享含隐藏文件」
    db.set_share_vio(conn, "ok1", 1)
    assert queries.torrent_ids(conn, queries.TorrentQuery(status="claimable")) == []
    s = queries.stats(conn)
    assert s["claimable"] == 0 and s["share_vio"] == 1
    assert queries.torrent_ids(conn, queries.TorrentQuery(share="vio")) == [ids[3]]
    # 还没读取过标记（-1）或分享还在处理中（状态 0）也不能认领
    db.set_share_vio(conn, "ok1", -1)
    assert queries.stats(conn)["claimable"] == 0 and s["share_vio"] == 1
    db.set_share_vio(conn, "ok1", 0)
    conn.execute("UPDATE shares SET share_state = 0 WHERE share_code = 'ok1'")
    assert queries.stats(conn)["claimable"] == 0
    conn.execute("UPDATE shares SET share_state = 1 WHERE share_code = 'ok1'")
    # 已完成但只有 99% 的，即使分享干净也不可认领
    db.upsert_tasks(conn, [make_task(ids[3], display="finished", status=2) | {"percentDone": 99}], 2)
    assert queries.stats(conn)["claimable"] == 0


def test_export_filtered_and_selected(conn):
    ids = seed(conn)
    e = queries.export_torrents(conn, queries.TorrentQuery(status="none"))
    assert e["source"] == "filtered" and e["count"] == 2 and e["filters"]["status"] == "none"
    e2 = queries.export_torrents(conn, btih_list=[ids[3], ids[0], ids[0]])
    assert e2["source"] == "selected" and [it["btih"] for it in e2["items"]] == [ids[0], ids[3]]


def add_shares(conn, ids):
    db.upsert_shares(conn, [
        {"share_code": "s1", "share_url": "https://115cdn.com/s/s1", "receive_code": "1a2b", "share_state": 1,
         "share_state_text": "正常", "created_at": 10},
        {"share_code": "s2", "share_url": "https://115cdn.com/s/s2", "receive_code": "", "share_state": 4,
         "share_state_text": "已取消", "created_at": 20}], created_at=1)
    db.upsert_share_items(conn, [{"btih": ids[0], "share_code": "s1", "cid": "10", "name": "a"},
                                 {"btih": ids[3], "share_code": "s2", "cid": "13", "name": "b"}], 5)
    db.set_share_vio(conn, "s1", 0)  # s1 正常且不含隐藏文件


def test_filter_and_item_by_share_status(conn):
    ids = seed(conn)
    add_shares(conn, ids)
    q = lambda **kw: [(it["btih"], it["share_group"]) for it in queries.list_torrents(conn, queries.TorrentQuery(**kw, page_size=100))["items"]]
    assert q(share="shared") == [(ids[0], "shared")]
    assert q(share="invalid") == [(ids[3], "invalid")]        # 所在分享已取消
    assert q(share="unshared") == [(ids[1], "unshared"), (ids[5], "unshared"), (ids[2], "unshared"), (ids[4], "unshared")]
    assert q(share="shared", status="failed") == [(ids[0], "shared")]  # 和其它筛选条件叠加
    assert q(share="bogus") == q()  # 未知取值忽略
    assert q(share="vio") == []     # s1 不含隐藏文件
    it = queries.list_torrents(conn, queries.TorrentQuery(share="shared"))["items"][0]
    assert it["share"] == {"share_code": "s1", "url": "https://115cdn.com/s/s1", "receive_code": "1a2b",
                           "link": "https://115cdn.com/s/s1?password=1a2b", "state": 1, "state_text": "正常", "shared_at": 5,
                           "have_vio": 0, "claim_ok": True, "claimed": False}
    db.mark_shares_claimed(conn, ["s1"])
    it = queries.list_torrents(conn, queries.TorrentQuery(share="shared"))["items"][0]
    assert it["share"]["claimed"] is True
    none = queries.list_torrents(conn, queries.TorrentQuery(share="unshared"))["items"][0]
    assert none["share"] is None
    assert queries.torrent_ids(conn, queries.TorrentQuery(share="invalid")) == [ids[3]]
    # 刷新后标记变成「含隐藏文件」
    db.set_share_vio(conn, "s1", 1)
    assert q(share="vio") == [(ids[0], "shared")]
    it = queries.list_torrents(conn, queries.TorrentQuery(share="vio"))["items"][0]
    assert it["share"]["have_vio"] == 1 and it["share"]["claim_ok"] is False


def test_stats_counts_by_share(conn):
    ids = seed(conn)
    assert queries.stats(conn)["by_share"] == {"unshared": 6, "shared": 0, "invalid": 0}
    add_shares(conn, ids)
    s = queries.stats(conn)
    assert s["by_share"] == {"unshared": 4, "shared": 1, "invalid": 1} and s["share_order"] == ["unshared", "shared", "invalid"]


def test_list_shares_and_share_torrents(conn):
    ids = seed(conn)
    assert queries.list_shares(conn) == {"count": 0, "items": [], "labels": queries.SHARE_LABEL}
    add_shares(conn, ids)
    lst = queries.list_shares(conn)
    assert lst["count"] == 2 and [x["share_code"] for x in lst["items"]] == ["s2", "s1"]  # 新的在前
    assert [(x["torrent_count"], x["active"], x["share_group"], x["link"], x["have_vio"], x["claim_ok"]) for x in lst["items"]] == [
        (1, False, "invalid", "https://115cdn.com/s/s2", -1, False), (1, True, "shared", "https://115cdn.com/s/s1?password=1a2b", 0, True)]
    assert lst["labels"]["vio"] == "分享含隐藏文件"
    st = queries.share_torrents(conn, "s1")
    assert st["count"] == 1 and st["items"][0]["btih"] == ids[0] and st["items"][0]["name"] == "annas_archive_a.torrent"
    assert st["link"] == "https://115cdn.com/s/s1?password=1a2b" and st["state_text"] == "正常"
    assert queries.share_torrents(conn, "nope") == {"share_code": "nope", "count": 0, "items": []}
    # 导出 JSON 里每个种子带分享信息
    e = queries.export_torrents(conn, btih_list=[ids[0]])
    assert e["items"][0]["share"]["share_code"] == "s1"


def test_share_text_lists_torrents_per_clean_share(conn):
    ids = seed(conn)
    assert queries.share_text(conn) == ""
    add_shares(conn, ids)
    block = ("总计：1 个种子\n\n分享 1\n链接：https://115cdn.com/s/s1?password=1a2b\n提取码：1a2b\n"
             "包含 1 个种子（info_hash  种子名）：\n" f"{ids[0]}  a\n")
    assert queries.share_text(conn) == block          # s2 已取消，不输出
    assert queries.share_text(conn, "s1") == block
    assert queries.share_text(conn, "s2") == ""
    # 含对匿名访客隐藏的文件、或还在处理中的分享，不进提交文本
    db.set_share_vio(conn, "s1", 1)
    assert queries.share_text(conn) == "" and queries.share_text(conn, "s1") == ""
    db.set_share_vio(conn, "s1", 0)
    conn.execute("UPDATE shares SET share_state = 0 WHERE share_code = 's1'")
    assert queries.share_text(conn) == ""
    conn.execute("UPDATE shares SET share_state = 1, have_vio = -1 WHERE share_code = 's1'")  # 还没读取过标记
    assert queries.share_text(conn) == ""


def test_init_db_fills_missing_share_links(tmp_path):
    """早期版本把 updateshare（不返回链接）的空 share_url 写进了库：init_db 按分享码补上链接，已有的不动。"""
    path = tmp_path / "legacy.db"
    db.init_db(path)
    c = db.connect(path)
    db.upsert_shares(c, [{"share_code": "a1", "share_url": "", "created_at": 1},
                         {"share_code": "a2", "share_url": "https://example.invalid/s/a2", "created_at": 1}])
    c.close()
    db.init_db(path)
    c = db.connect(path)
    assert dict(c.execute("SELECT share_code, share_url FROM shares").fetchall()) == {
        "a1": "https://115cdn.com/s/a1", "a2": "https://example.invalid/s/a2"}
    c.close()
