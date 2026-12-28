"""API 层：路由、参数校验、错误映射、提交流、目录浏览。"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app import client115, config, db, main
from tests.conftest import Fake115, hashes, make_task, make_torrent


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "api.db")
    monkeypatch.setattr(config, "PAGE_DELAY", 0)
    monkeypatch.setattr(config, "BATCH_DELAY", 0)
    db.init_db()
    ids = hashes(4)
    with db.connect() as conn:
        db.replace_torrents(conn, [make_torrent(h, domains=["literature"]) for h in ids], 1)
        db.upsert_tasks(conn, [make_task(ids[0], display="failed"), make_task(ids[1], display="finished")], 1)
        db.meta_set(conn, {"domains": json.dumps([{"id": "literature", "zh": "文学小说", "en": "Literature", "color": "#d94b4b"}]),
                           "sources": json.dumps([{"id": "libgen_li_non_fic", "zh": "非虚构", "en": "x"}])})
    fake = Fake115()
    monkeypatch.setattr(main, "_client", fake)
    c = TestClient(main.app)
    c.ids, c.fake = ids, fake
    yield c


def test_index_and_meta(client):
    r = client.get("/")
    assert r.status_code == 200 and "SaveAnna" in r.text
    m = client.get("/api/meta").json()
    assert m["torrents_count"] == 4 and m["tasks_count"] == 2
    assert m["domains"][0]["zh"] == "文学小说" and m["status_labels"]["failed"] == "失败"
    assert m["save_dir"]["configured"] is False and m["limits"]["add_batch"] == 115
    assert m["limits"]["claim_batch"] == 2000


def test_torrents_filters_and_pagination(client):
    r = client.get("/api/torrents", params={"status": "failed"}).json()
    assert r["total"] == 1 and r["items"][0]["task"]["display_status"] == "failed"
    r = client.get("/api/torrents", params={"page_size": 2, "page": 2}).json()
    assert len(r["items"]) == 2 and r["pages"] == 2
    r = client.get("/api/torrents", params={"domain": "literature,papers", "danger": "dead"}).json()
    assert r["total"] == 4
    ids = client.get("/api/torrents/ids", params={"status": "none"}).json()
    assert ids["count"] == 2 and set(ids["ids"]) == set(client.ids[2:])


def test_export_endpoints(client):
    r = client.get("/api/export", params={"status": "none"})
    assert r.status_code == 200 and "attachment" in r.headers["content-disposition"]
    body = r.json()
    assert body["count"] == 2 and body["items"][0]["magnet"].startswith("magnet:?")
    r = client.post("/api/export", json={"btih": [client.ids[0]]})
    assert r.json()["count"] == 1 and r.json()["source"] == "selected"


def test_sync_115_endpoint(client):
    fake = client.fake
    fake.pages = {(12, 1): {"state": True, "tasks": [make_task(client.ids[0], display="downloading"), make_task("f" * 40)],
                            "count": 2, "page_count": 1, "quota": 947, "total": 2000},
                  (9, 1): {"state": True, "tasks": [make_task("e" * 40)], "count": 1, "page_count": 1,
                           "quota": 947, "total": 2000},
                  (11, 1): {"state": True, "tasks": [], "count": 0, "page_count": 0, "quota": 947, "total": 2000}}
    r = client.post("/api/sync/115", params={"page_size": 500, "max_pages": 3, "auto": True})
    assert r.status_code == 200
    d = r.json()
    assert d["tasks_kept"] == 1 and d["stopped_by"] == "end" and d["quota"] == 947
    assert d["mode"] == "incremental" and d["tasks_changed"] == 1
    assert d["counts"] == {"active": 2, "failed": 1, "finished": 0}
    m = client.get("/api/meta").json()
    assert m["115"]["quota"] == 947 and m["tasks_count"] == 2
    # 全量模式会清理已不在 115 的任务（ids[1] 没再出现）
    r = client.post("/api/sync/115", params={"page_size": 500, "max_pages": 3, "auto": True, "full": True})
    assert r.json()["mode"] == "full" and r.json()["tasks_removed"] == 1


def test_folders_endpoint(client):
    r = client.get("/api/folders", params={"cid": "123", "offset": 5})
    assert r.status_code == 200
    assert r.json()["items"][0]["name"] == "目标"
    assert ("list_folders", "123", 5) in client.fake.calls
    assert client.get("/api/folders", params={"cid": "abc"}).status_code == 400


def test_submit_preview_and_stream(client):
    ids = client.ids
    r = client.post("/api/submit/preview", json={"btih": ids})
    assert r.json() == {"new": 2, "retry": 1, "skipped": {"finished": 1}, "unknown": 0, "total": 3}
    client.fake.pages = {(12, 1): {"state": True, "tasks": [make_task(h) for h in ids], "count": 4, "page_count": 1},
                         (9, 1): {"state": True, "tasks": [], "count": 0, "page_count": 0},
                         (11, 1): {"state": True, "tasks": [], "count": 0, "page_count": 0}}
    r = client.post("/api/submit", json={"btih": ids, "wp_path_id": "359"})
    assert r.status_code == 200
    events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert events[0]["type"] == "start" and events[-1]["type"] == "done"
    adds = [c for c in client.fake.calls if c[0] == "add_tasks"]
    assert [len(a[1]) for a in adds] == [1, 2] and all(a[2] == "359" for a in adds)
    assert client.post("/api/submit", json={"btih": []}).status_code == 422


def test_account_endpoint(client):
    r = client.get("/api/account")
    assert r.status_code == 200
    d = r.json()
    assert d["user_name"] == "测试账号" and d["used"] == 250 and d["total"] == 1000
    assert client.get("/api/account").json()["cached"] is True
    assert client.get("/api/account", params={"refresh": True}).json()["cached"] is False


def test_error_mapping(client, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_client", None)
    monkeypatch.setattr(config, "COOKIE_FILE", tmp_path / "missing.txt")
    r = client.post("/api/sync/115")
    assert r.status_code == 400 and "cookie" in r.json()["detail"]
    fake = Fake115(fail={"list_tasks": client115.LoginExpired("task_lists", "Cookie 已失效，请更新")})
    monkeypatch.setattr(main, "_client", fake)
    r = client.post("/api/sync/115")
    assert r.status_code == 401
    fake = Fake115(fail={"list_tasks": client115.ApiError115("task_lists", "boom")})
    monkeypatch.setattr(main, "_client", fake)
    assert client.post("/api/sync/115").status_code == 502
    with main.services.exclusive():
        assert client.post("/api/sync/115").status_code == 409
