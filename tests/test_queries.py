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
    assert s["total"] == 6 and s["unsaved"] == 4
    assert s["by_danger"] == {"dead": 3, "critical": 3}
    assert s["by_status"] == {"failed": 1, "downloading": 1, "finished": 1, "other": 1, "none": 2}


def test_export_filtered_and_selected(conn):
    ids = seed(conn)
    e = queries.export_torrents(conn, queries.TorrentQuery(status="none"))
    assert e["source"] == "filtered" and e["count"] == 2 and e["filters"]["status"] == "none"
    e2 = queries.export_torrents(conn, btih_list=[ids[3], ids[0], ids[0]])
    assert e2["source"] == "selected" and [it["btih"] for it in e2["items"]] == [ids[0], ids[3]]
