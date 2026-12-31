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
    monkeypatch.setattr(config, "WP_PATH_ID", "")
    monkeypatch.setattr(config, "PAGE_DELAY", 0)
    monkeypatch.setattr(config, "BATCH_DELAY", 0)
    monkeypatch.setattr(config, "SHARE_DELAY", 0)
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
    # 首页和静态文件每次协商（ETag），浏览器不会一直用旧副本；接口不受影响
    assert r.headers["cache-control"] == "no-cache"
    js = client.get("/static/app.js")
    assert js.status_code == 200 and js.headers["cache-control"] == "no-cache" and js.headers.get("etag")
    cached = client.get("/static/app.js", headers={"if-none-match": js.headers["etag"]})
    assert cached.status_code == 304 and cached.headers["cache-control"] == "no-cache"
    m = client.get("/api/meta")
    assert "cache-control" not in m.headers
    m = m.json()
    assert m["torrents_count"] == 4 and m["tasks_count"] == 2
    assert m["domains"][0]["zh"] == "文学小说" and m["status_labels"]["failed"] == "失败"
    assert m["save_dir"]["configured"] is False and m["limits"]["add_batch"] == 115
    assert m["limits"]["claim_batch"] == 2000


def test_settings_are_saved_and_applied(client, monkeypatch):
    for name in ("SAVEANNA_DATA_URL", "PAGE_DELAY", "BATCH_DELAY", "SHARE_DELAY", "SHARE_DAILY_LIMIT", "WP_PATH_ID", "SHARE_CODE", "DEFAULT_PAGE_SIZE", "SHARE_BATCH"):
        monkeypatch.setattr(config, name, getattr(config, name))
    current = client.get("/api/settings").json()
    assert current["page_size"] == config.DEFAULT_PAGE_SIZE
    response = client.put("/api/settings", json={
        "saveanna_url": "https://example.invalid",
        "page_delay": 0.2,
        "batch_delay": 0.4,
        "share_delay": 2.5,
        "share_daily_limit": 25,
        "wp_path_id": "359",
        "share_code": "a1b2",
        "page_size": 300,
        "share_batch": 8,
        "cookie": "",
    })
    assert response.status_code == 200
    assert response.json()["has_cookie"] is current["has_cookie"]
    assert client.get("/api/settings").json()["share_daily_limit"] == 25
    assert config.SAVEANNA_DATA_URL == "https://example.invalid/save-progress/data.json"
    assert config.PAGE_DELAY == 0.2 and config.BATCH_DELAY == 0.4
    assert config.SHARE_DELAY == 2.5 and config.SHARE_DAILY_LIMIT == 25
    assert config.WP_PATH_ID == "359" and config.DEFAULT_PAGE_SIZE == 300
    assert client.put("/api/settings", json={
        "saveanna_url": "file:///tmp/data.json", "page_delay": 0.5, "batch_delay": 1, "share_delay": 1,
        "share_daily_limit": 1, "wp_path_id": "", "share_code": "",
        "page_size": 500, "share_batch": 10,
    }).status_code == 400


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
        # 分享是流式接口：互斥错误以事件形式给出
        r = client.post("/api/share", json={"wp_path_id": "100"})
        assert r.status_code == 200 and json.loads(r.text.splitlines()[-1])["type"] == "error"
        assert "正在进行" in json.loads(r.text.splitlines()[-1])["message"]


def test_share_preview_stream_and_shares(client):
    ids = client.ids
    fake = client.fake
    # 115 任务里只有 ids[1] 已完成 100%（有下载结果 id）；分享对象全部来自任务，不看任何目录
    fake.pages = {(12, 1): {"tasks": [], "count": 0, "page_count": 0},
                  (11, 1): {"tasks": [make_task(ids[1], fid="f1")], "count": 1, "page_count": 1}}
    r = client.post("/api/share/preview", json={"per_share": 100})
    assert r.status_code == 200
    d = r.json()
    assert d["total"] == 1 and d["batches"] == [1] and d["per_share"] == 100
    assert d["excluded"] == {"shared": 0, "active": 0, "incomplete": 0}
    assert d["groups"] == [{"wp_path_id": "100", "count": 1, "shares": 1, "name": "目标"}]
    assert not fake.sent  # 预演不创建分享

    r = client.post("/api/share", json={"receive_code": "1a2b"})
    assert r.status_code == 200
    events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert events[0]["type"] == "progress" and events[-1]["type"] == "done"
    assert events[-1]["summary"] == {"created": 1, "shared": 1, "failed": 0}
    assert events[-1]["shares"][0]["link"] == "https://115cdn.com/s/code1?password=1a2b"
    assert fake.sent == [["f1"]]

    r = client.get("/api/shares").json()
    assert r["count"] == 1 and r["items"][0]["torrent_count"] == 1 and r["items"][0]["receive_code"] == "1a2b"
    r = client.get("/api/shares/code1/torrents").json()
    assert r["count"] == 1 and r["items"][0]["btih"] == ids[1]
    # 列表 / 导出按分享状态筛选
    r = client.get("/api/torrents", params={"share": "shared"}).json()
    assert r["total"] == 1 and r["items"][0]["share"]["share_code"] == "code1"
    assert client.get("/api/torrents", params={"share": "unshared"}).json()["total"] == 3
    assert client.get("/api/export", params={"share": "shared"}).json()["count"] == 1
    assert client.get("/api/stats").json()["by_share"] == {"unshared": 3, "shared": 1, "invalid": 0}
    # 刚建的分享还在处理中（状态 0）→ 还不可认领
    assert client.get("/api/stats").json()["claimable"] == 0
    m = client.get("/api/meta").json()
    assert m["limits"]["share_batch"] == 10 and m["share_labels"]["shared"] == "已分享"

    # 刷新状态：只更新本工具创建的分享，并读取「含隐藏文件」标记
    fake.remote = [{"share_code": "code1", "share_state": 1, "share_state_text": "正常", "receive_code": "1a2b",
                    "share_url": "https://115cdn.com/s/code1"},
                   {"share_code": "personal", "share_state": 1, "share_state_text": "正常"}]
    r = client.post("/api/shares/refresh").json()
    assert (r["total"], r["updated"], r["missing"], r["vio"]) == (2, 1, 0, 0)
    assert r["shares"]["items"][0]["share_state"] == 1 and r["shares"]["count"] == 1
    assert r["shares"]["items"][0]["claim_ok"] is True and r["shares"]["items"][0]["have_vio"] == 0
    assert client.get("/api/torrents", params={"share": "shared"}).json()["total"] == 1
    assert client.get("/api/stats").json()["claimable"] == 1  # 分享正常且不含隐藏文件 → 可认领
    # 提交文本（SaveAnna 批量上传用）：链接 + 提取码 + 种子清单（种子名 = 任务名）
    r = client.get("/api/shares/text")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert r.text == ("总计：1 个种子\n\n分享 1\n链接：https://115cdn.com/s/code1?password=1a2b\n提取码：1a2b\n"
                      "包含 1 个种子（info_hash  种子名）：\n" f"{ids[1]}  n_{ids[1][:6]}\n")
    assert client.get("/api/shares/code1/text").text == r.text
    r = client.get("/api/shares/text", params={"download": True})
    assert "attachment" in r.headers["content-disposition"] and "saveanna-shares-" in r.headers["content-disposition"]
    assert r.text.startswith("总计：1 个种子\n\n")

    # 分享含对匿名访客隐藏的文件（列表条目带 have_vio_file=1）：不能认领，也不进提交文本
    fake.remote[0]["have_vio_file"] = 1
    r = client.post("/api/shares/refresh").json()
    assert r["vio"] == 1 and r["shares"]["items"][0]["claim_ok"] is False
    s = client.get("/api/stats").json()
    assert s["claimable"] == 0 and s["share_vio"] == 1
    assert client.get("/api/torrents", params={"status": "claimable"}).json()["total"] == 0
    assert client.get("/api/torrents", params={"share": "vio"}).json()["total"] == 1
    assert client.get("/api/shares/text").text == ""


def test_share_single_endpoints(client):
    ids, fake = client.ids, client.fake
    fake.pages = {(12, 1): {"tasks": [], "count": 0, "page_count": 0},
                  (11, 1): {"tasks": [make_task(ids[1], fid="f1")], "count": 1, "page_count": 1}}
    # 预演只看库：ids[0] 失败、ids[1] 已完成但没有下载结果 id（要拉任务列表才能判定）、另一个不在种子里
    r = client.post("/api/shares/single/preview", json={"btih": [ids[0], ids[1], "0" * 40]})
    assert r.status_code == 200 and not fake.calls
    assert r.json() == {"selected": 3, "total": 1, "ready": 0, "pending": 1,
                        "excluded": {"unknown": 1, "unfinished": 1}, "quota": {"limit": 100, "used": 0, "left": 100}}
    # 运行：先拉任务列表补 id，再为 ids[1] 建单独分享（重复 / 大写的 hash 只算一次）
    r = client.post("/api/shares/single", json={"btih": [ids[0], ids[1].upper(), ids[1]], "receive_code": "1a2b"})
    assert r.status_code == 200
    events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert events[0]["type"] == "progress" and events[-1]["type"] == "done"
    assert events[-1]["summary"] == {"created": 1, "shared": 1, "failed": 0}
    assert events[-1]["shares"] == [{"share_code": "code1", "url": "https://115cdn.com/s/code1",
                                     "link": "https://115cdn.com/s/code1?password=1a2b", "receive_code": "1a2b",
                                     "state_text": "处理中", "count": 1, "btih": ids[1], "name": f"n_{ids[1][:6]}"}]
    assert fake.sent == [["f1"]]
    it = client.get("/api/torrents", params={"q": ids[1]}).json()["items"][0]
    assert it["task"]["file_id"] == "f1" and it["share"]["share_code"] == "code1"
    assert client.get("/api/stats").json()["by_share"]["shared"] == 1
    assert client.get("/api/meta").json()["single_labels"]["shared"] == "已在有效分享中"
    # 参数校验
    assert client.post("/api/shares/single", json={"btih": ["xyz"]}).status_code == 400
    assert client.post("/api/shares/single", json={"btih": [ids[1], "0" * 39]}).status_code == 400
    assert client.post("/api/shares/single", json={"btih": ids[1]}).status_code == 422
    assert client.post("/api/shares/single", json={"btih": []}).status_code == 422
    assert client.post("/api/shares/single", json={"btih": [ids[1]], "receive_code": "!!!!"}).status_code == 400
    assert client.post("/api/shares/single", json={"btih": [ids[1]], "receive_code": "密码密码"}).status_code == 400
    assert client.post("/api/shares/single/preview", json={"btih": ["abc"]}).status_code == 400
    assert len(fake.sent) == 1


def test_mark_claimable_shares_as_claimed(client):
    with db.connect() as conn:
        db.upsert_shares(conn, [
            {"share_code": "clean1", "share_url": "https://115cdn.com/s/clean1", "share_state": 1},
            {"share_code": "clean2", "share_url": "https://115cdn.com/s/clean2", "share_state": 1},
            {"share_code": "hidden", "share_url": "https://115cdn.com/s/hidden", "share_state": 1},
        ], created_at=1)
        db.set_share_vio(conn, "clean1", 0)
        db.set_share_vio(conn, "clean2", 0)
        db.set_share_vio(conn, "hidden", 1)

    r = client.post("/api/shares/mark-claimed", json={"share_codes": ["clean2", "hidden"]})
    assert r.status_code == 200 and r.json() == {"marked": 1}
    r = client.post("/api/shares/mark-claimed", json={"all_claimable": True})
    assert r.status_code == 200 and r.json() == {"marked": 1}
    items = {item["share_code"]: item for item in client.get("/api/shares").json()["items"]}
    assert items["clean1"]["claimed"] is True
    assert items["clean2"]["claimed"] is True
    assert items["hidden"]["claimed"] is False
    assert client.post("/api/shares/mark-claimed", json={}).status_code == 400


def test_share_rebuild_endpoints(client):
    """一键重建含隐藏文件的分享：预演只看库；运行时为其中每个种子各建一个单独分享。只有 1 个种子的分享不算。"""
    ids, fake = client.ids, client.fake
    with db.connect() as conn:
        db.upsert_shares(conn, [{"share_code": "vio1", "share_url": "https://115cdn.com/s/vio1", "share_state": 1, "created_at": 1},
                                {"share_code": "solo1", "share_url": "https://115cdn.com/s/solo1", "share_state": 1, "created_at": 2}])
        db.upsert_share_items(conn, [{"btih": ids[1], "share_code": "vio1", "cid": "f1", "name": "b"},
                                     {"btih": ids[2], "share_code": "vio1", "cid": "f2", "name": "c"},
                                     {"btih": ids[3], "share_code": "solo1", "cid": "f3", "name": "d"}], 1)
        db.set_share_vio(conn, "vio1", 1)
        db.set_share_vio(conn, "solo1", 1)  # 只有 1 个种子：被隐藏的就是它自己，重建没用
    fake.pages = {(12, 1): {"tasks": [], "count": 0, "page_count": 0},
                  (11, 1): {"tasks": [make_task(ids[1], fid="f1"), make_task(ids[2], fid="f2")], "count": 2, "page_count": 1}}
    r = client.post("/api/shares/rebuild/preview", json={})
    assert r.status_code == 200 and not fake.calls
    assert r.json() == {"selected": 2, "total": 2, "ready": 0, "pending": 2, "excluded": {}, "shares": [{"share_code": "vio1", "count": 2}],
                        "quota": {"limit": 100, "used": 0, "left": 100}}
    assert client.post("/api/shares/rebuild/preview", json={"share_code": "solo1"}).json()["total"] == 0
    assert client.post("/api/shares/rebuild/preview", json={"share_code": "nope"}).json()["total"] == 0
    assert client.post("/api/shares/rebuild/preview", json={"share_code": "x-y"}).status_code == 400
    r = client.post("/api/shares/rebuild", json={"share_code": "vio1", "receive_code": "1a2b"})
    assert r.status_code == 200
    events = [json.loads(line) for line in r.text.splitlines() if line.strip()]
    assert events[-1]["type"] == "done" and events[-1]["summary"] == {"created": 2, "shared": 2, "failed": 0}
    assert [s["btih"] for s in events[-1]["shares"]] == [ids[1], ids[2]] and fake.sent == [["f1"], ["f2"]]
    assert events[-1]["cancelled"] == ["vio1"] and ("share_cancel", "vio1") in fake.calls  # 都重建成功 → 取消原分享
    assert client.get("/api/torrents", params={"q": ids[1]}).json()["items"][0]["share"]["share_code"] == "code1"
    assert client.get("/api/torrents", params={"q": ids[3]}).json()["items"][0]["share"]["share_code"] == "solo1"
    assert client.post("/api/shares/rebuild", json={"share_code": "vio1", "receive_code": "!!"}).status_code == 400
    assert client.post("/api/shares/rebuild", json={"share_code": "x y"}).status_code == 400


def test_share_validation(client):
    fake = client.fake
    assert client.post("/api/share", json={"receive_code": "!!"}).status_code == 400
    assert client.post("/api/share", json={"receive_code": "12345"}).status_code == 400
    assert client.get("/api/shares/x-y/torrents").status_code == 400
    assert not fake.calls
    # 不传每批数量 → 默认 10；限制在 1–100
    fake.pages = {(12, 1): {"tasks": [], "count": 0, "page_count": 0}, (11, 1): {"tasks": [], "count": 0, "page_count": 0}}
    assert client.post("/api/share/preview", json={}).json()["per_share"] == 10
    assert client.post("/api/share/preview", json={"per_share": 500}).json()["per_share"] == 100
    assert client.post("/api/share/preview", json={"per_share": -5}).json()["per_share"] == 1
