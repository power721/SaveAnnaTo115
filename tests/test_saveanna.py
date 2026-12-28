"""saveanna 同步：只保留死种/濒危，整体替换，写入 meta。"""

from __future__ import annotations

from app import db, saveanna
from tests.conftest import make_torrent

DATA = {
    "generated_at": "2026-12-28T11:16:55+00:00", "scrape_time": "2026-12-28T10:10:07Z",
    "stats": {"total": 4},
    "domains": [{"id": "literature", "zh": "文学小说", "en": "Literature", "color": "#d94b4b"}],
    "sources": [{"id": "libgen_li_non_fic", "zh": "LibGen.li 非虚构", "en": "x"}],
    "torrents": [
        make_torrent("a" * 40, danger="dead"),
        make_torrent("b" * 40, danger="critical", seeders=2),
        make_torrent("c" * 40, danger="endangered", seeders=4),
        make_torrent("d" * 40, danger="healthy", seeders=9),
    ],
}


def test_filter_focus_keeps_dead_and_critical_only():
    got = [t["btih"][0] for t in saveanna.filter_focus(DATA)]
    assert got == ["a", "b"]


def test_sync_saveanna_replaces_table_and_stores_meta(conn):
    assert saveanna.sync_saveanna(conn, DATA)["count"] == 2
    rows = conn.execute("SELECT btih, claimed, domains FROM torrents ORDER BY btih").fetchall()
    assert [r["btih"][0] for r in rows] == ["a", "b"]
    assert rows[0]["claimed"] == 0 and rows[0]["domains"] == '["literature"]'
    assert db.meta_get(conn, "generated_at") == DATA["generated_at"]
    assert db.meta_get_json(conn, "domains")[0]["zh"] == "文学小说"
    assert int(db.meta_get(conn, "last_saveanna_sync")) > 0

    # 第二次同步：c 从 endangered 变为 dead 应被加入，a 若变 healthy 应被移除
    data2 = dict(DATA, torrents=[make_torrent("a" * 40, danger="healthy"), make_torrent("c" * 40, danger="dead")])
    saveanna.sync_saveanna(conn, data2)
    assert [r[0][0] for r in conn.execute("SELECT btih FROM torrents ORDER BY btih")] == ["c"]
