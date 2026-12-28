"""测试公共夹具：临时数据库、种子数据、假 115 客户端。"""

from __future__ import annotations

import sqlite3

import pytest

from app import client115, config, db


def make_torrent(btih: str, danger="dead", name=None, domains=None, source="libgen_li_non_fic",
                 seeders=0, size_gb=1.0, claimed=False, submitted=False) -> dict:
    return {
        "btih": btih, "name": name or f"t_{btih[:6]}.torrent", "domains": domains or ["literature"],
        "source": source, "danger": danger, "seeders": seeders, "size_gb": size_gb,
        "claimed": claimed, "submitted": submitted, "claim_count": int(claimed),
        "submission_count": int(submitted),
    }


def make_task(info_hash: str, status=2, display="finished", url=None, wp_path_id="100", add_time=1700000000,
              fid=None, percent=None) -> dict:
    t = {
        "info_hash": info_hash, "name": f"n_{info_hash[:6]}", "status": status, "display_status": display,
        "status_text": display, "percentDone": 100 if display == "finished" else 0, "size": 1234,
        "url": url or f"magnet:?xt=urn:btih:{info_hash}", "add_time": add_time, "last_update": add_time,
        "wp_path_id": wp_path_id,
    }
    if fid is not None:
        t["file_id"] = t["delete_file_id"] = fid
    if percent is not None:
        t["percentDone"] = percent
    return t


def entry(cid: str, name: str = "folder") -> dict:
    """分享目录里的一个条目（文件夹）。"""
    return {"cid": cid, "name": name, "pid": "100", "is_dir": True}


def hashes(n: int, prefix: str = "a") -> list[str]:
    """生成 n 个 40 位十六进制 info_hash。"""
    return [(prefix + f"{i:039d}")[:40] for i in range(n)]


class Fake115:
    """记录调用并返回预设页面的假客户端。``fail`` 可按方法名抛异常。

    分享相关：``dir_items`` 是分享目录里的条目；``remote`` 是 115 上已有的分享列表（刷新状态用）。
    """

    def __init__(self, pages: dict | None = None, fail: dict | None = None, dir_items: list | None = None,
                 remote: list | None = None):
        self.pages = pages or {}
        self.fail = fail or {}
        self.calls: list[tuple] = []
        self.dir_items = dir_items or []
        self.remote = remote or []
        self.sent: list[list[str]] = []      # 每次 share_send 的 file_ids
        self.codes: dict[str, str] = {}      # share_code → updateshare 设置的提取码

    def _maybe(self, name):
        if name in self.fail:
            raise self.fail[name]

    def list_tasks(self, page, page_size, stat=None):
        self.calls.append(("list_tasks", page, page_size, stat))
        self._maybe("list_tasks")
        key = (stat, page) if stat is not None else page  # 按状态拉时用 (stat, page) 作键
        return self.pages.get(key, {"tasks": [], "count": 0, "page_count": 0})

    def get_sign(self):
        self.calls.append(("get_sign",))
        self._maybe("get_sign")
        return "sign", 1700000000

    def delete_tasks(self, hashes_, sign, time):
        self.calls.append(("delete_tasks", list(hashes_)))
        self._maybe("delete_tasks")
        return {"state": True}

    def add_tasks(self, urls, wp_path_id, sign, time):
        self.calls.append(("add_tasks", list(urls), wp_path_id))
        self._maybe("add_tasks")
        return {"state": True}

    def list_folders(self, cid=0, offset=0, limit=115):
        self.calls.append(("list_folders", str(cid), offset))
        self._maybe("list_folders")
        return {"cid": str(cid), "count": 1, "offset": 0, "limit": limit,
                "path": [{"cid": "0", "name": "根目录"}, {"cid": "9", "name": "目标"}],
                "items": [{"cid": "9", "name": "目标", "pid": str(cid)}]}

    def user_info(self):
        self.calls.append(("user_info",))
        self._maybe("user_info")
        return {"user_name": "测试账号", "user_id": 123, "face": "https://example.invalid/a.jpg", "vip": 1}

    def storage_info(self):
        self.calls.append(("storage_info",))
        self._maybe("storage_info")
        return {"1": {"total": 1000, "size_used": 250, "size_remain": 750}, "4": {"total": 1000, "used": 0}}

    # ---- 分享 ----
    def list_entries(self, cid=0, offset=0, limit=1150):
        self.calls.append(("list_entries", str(cid), offset))
        self._maybe("list_entries")
        return {"cid": str(cid), "count": len(self.dir_items), "offset": offset, "limit": limit,
                "path": [], "items": self.dir_items[offset:offset + limit]}

    def share_send(self, file_ids):
        self.calls.append(("share_send", list(file_ids)))
        self._maybe("share_send")
        self.sent.append([str(f) for f in file_ids])
        code = f"code{len(self.sent)}"
        return {"share_code": code, "share_url": f"https://115cdn.com/s/{code}", "receive_code": "sys0",
                "share_state": 0, "share_title": "等个文件(夹)"}

    def share_update(self, share_code, receive_code="", share_duration=-1):
        self.calls.append(("share_update", share_code, receive_code, share_duration))
        self._maybe("share_update")
        if receive_code:
            self.codes[share_code] = receive_code
        return {"share_code": share_code}

    def share_info(self, share_code):
        self.calls.append(("share_info", share_code))
        self._maybe("share_info")
        return {"share_code": share_code, "share_url": f"https://115cdn.com/s/{share_code}",
                "receive_code": self.codes.get(share_code, "sys0"), "share_duration": -1, "share_ex_time": -1,
                "share_state": 0, "share_state_text": "处理中", "share_title": "", "folder_count": 0,
                "file_size": 0, "create_time": 1700000000}

    def share_list(self, offset=0, limit=100):
        self.calls.append(("share_list", offset))
        self._maybe("share_list")
        return {"count": len(self.remote), "offset": offset, "limit": limit,
                "items": self.remote[offset:offset + limit]}


@pytest.fixture
def conn(tmp_path) -> sqlite3.Connection:
    c = db.connect(tmp_path / "test.db")
    c.executescript(db.SCHEMA)
    yield c
    c.close()


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(config, "PAGE_DELAY", 0)
    monkeypatch.setattr(config, "BATCH_DELAY", 0)


@pytest.fixture
def fake_client() -> Fake115:
    return Fake115()


def write_cookie(tmp_path, text: str = "UID=123_abc; CID=c1; SEID=s1; KID=k1"):
    p = tmp_path / "cookie.txt"
    p.write_text(text, encoding="utf-8")
    return p


__all__ = ["make_torrent", "make_task", "hashes", "entry", "Fake115", "write_cookie", "client115", "config", "db"]
