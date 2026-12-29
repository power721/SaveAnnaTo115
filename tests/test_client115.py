"""client115：cookie 解析、请求编码、错误映射、目录列表解析。"""

from __future__ import annotations

from urllib.parse import parse_qs

import httpx
import pytest

from app import client115
from tests.conftest import write_cookie


def make_client(tmp_path, handler, cookie_text=None):
    cookie = write_cookie(tmp_path) if cookie_text is None else write_cookie(tmp_path, cookie_text)
    return client115.Client115(cookie_file=cookie, transport=httpx.MockTransport(handler))


def form_of(request: httpx.Request) -> dict[str, list[str]]:
    return parse_qs(request.content.decode(), keep_blank_values=True)


def test_parse_cookie_variants():
    assert client115.parse_cookie("UID=1_a; CID=c; SEID=s") == {"UID": "1_a", "CID": "c", "SEID": "s"}
    assert client115.parse_cookie("Cookie: UID=1_a;CID=c\nSEID=s\n") == {"UID": "1_a", "CID": "c", "SEID": "s"}
    assert client115.uid_from_cookie({"UID": "12345_1700000000"}) == "12345"
    assert client115.uid_from_cookie({"UID": "12345"}) == "12345"


def test_cookie_file_missing_or_invalid(tmp_path):
    c = client115.Client115(cookie_file=tmp_path / "nope.txt", transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    with pytest.raises(client115.CookieError):
        c.cookie_header()
    c2 = make_client(tmp_path, lambda r: httpx.Response(200, json={}), cookie_text="UID=1; foo=bar")
    with pytest.raises(client115.CookieError):
        c2.uid()


def test_list_tasks_request_shape(tmp_path):
    seen = {}

    def handler(request):
        seen["method"] = request.method
        seen["params"] = dict(request.url.params)
        seen["body"] = request.content
        seen["cookie"] = request.headers["cookie"]
        seen["origin"] = request.headers["origin"]
        seen["referer"] = request.headers["referer"]
        return httpx.Response(200, json={"state": True, "tasks": [], "count": 3, "page_count": 1,
                                         "quota": 9, "total": 2000})

    c = make_client(tmp_path, handler)
    d = c.list_tasks(2, 500)
    assert d["count"] == 3 and d["quota"] == 9
    assert seen["method"] == "POST" and seen["body"] == b""
    assert seen["params"] == {"ac": "task_lists", "page": "2", "page_size": "500"}
    assert seen["cookie"].startswith("UID=123_abc") and "CID=c1" in seen["cookie"]
    assert seen["origin"] == "https://115.com" and seen["referer"] == "https://115.com/"


def test_list_tasks_with_stat_filter(tmp_path):
    seen = {}

    def handler(request):
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"state": True, "tasks": [], "count": 0})
    make_client(tmp_path, handler).list_tasks(3, 500, stat=11)
    assert seen["params"] == {"ac": "task_lists", "page": "3", "page_size": "500", "stat": "11"}


def test_get_sign(tmp_path):
    def handler(request):
        assert request.method == "GET"
        assert dict(request.url.params) == {"ct": "clouddownload", "ac": "space"}
        return httpx.Response(200, json={"state": True, "sign": "abc", "time": 1700000001})
    assert make_client(tmp_path, handler).get_sign() == ("abc", 1700000001)


def test_delete_tasks_form(tmp_path):
    def handler(request):
        assert dict(request.url.params) == {"ac": "task_del"}
        f = form_of(request)
        assert f["sign"] == ["s"] and f["time"] == ["1700000000"] and f["uid"] == ["123"]
        assert f["flag"] == ["0"]
        assert [f["hash[0]"][0], f["hash[1]"][0]] == ["aa", "bb"]
        assert request.headers["content-type"].startswith("application/x-www-form-urlencoded")
        return httpx.Response(200, json={"state": True})
    make_client(tmp_path, handler).delete_tasks(["aa", "bb"], "s", 1700000000)


def test_add_tasks_form(tmp_path):
    def handler(request):
        assert dict(request.url.params) == {"ac": "add_task_urls"}
        f = form_of(request)
        assert f["savepath"] == [""]
        assert "wp_path_id" not in f
        assert f["url[0]"] == ["magnet:?xt=urn:btih:aa&dn=x"]
        return httpx.Response(200, json={"state": True})
    make_client(tmp_path, handler).add_tasks(["magnet:?xt=urn:btih:aa&dn=x"], "", "s", 1)

    def handler2(request):
        assert form_of(request)["wp_path_id"] == ["359"]
        return httpx.Response(200, json={"state": True})
    make_client(tmp_path, handler2).add_tasks(["magnet:?x"], "359", "s", 1)


def test_user_info_and_storage_info(tmp_path):
    def handler(request):
        p = dict(request.url.params)
        assert request.headers["cookie"].startswith("UID=123_abc")
        if request.url.host == "my.115.com":
            assert p == {"ct": "ajax", "ac": "nav"}
            return httpx.Response(200, json={"state": True, "data": {"user_name": "甲", "user_id": 123, "face": "f", "vip": 1}})
        assert request.url.host == "115.com" and request.url.path == "/index.php"
        assert p == {"ct": "ajax", "ac": "get_storage_info"}
        return httpx.Response(200, json={"1": {"total": 10, "size_used": 4, "size_remain": 6}})
    c = make_client(tmp_path, handler)
    assert c.user_info()["user_name"] == "甲"
    assert c.storage_info()["1"]["total"] == 10


def test_storage_info_rejects_bad_shape(tmp_path):
    c = make_client(tmp_path, lambda r: httpx.Response(200, json={"foo": 1}))
    with pytest.raises(client115.ApiError115):
        c.storage_info()


def test_move_files_form(tmp_path):
    def handler(request):
        assert request.method == "POST" and request.url.path == "/files/move"
        assert dict(request.url.params) == {}
        f = form_of(request)
        assert f["pid"] == ["100"] and f["format"] == ["json"]
        assert [f["fid[0]"][0], f["fid[1]"][0]] == ["11", "22"]
        return httpx.Response(200, json={"state": True})
    make_client(tmp_path, handler).move_files(["11", "22"], "100")


def test_share_endpoints_request_shape(tmp_path):
    def handler(request):
        p, f = dict(request.url.params), form_of(request)
        assert request.headers["cookie"].startswith("UID=123_abc")
        if request.url.path == "/share/send":
            # user_id 是 UID cookie 下划线前的数字；file_ids 用逗号连接
            assert request.method == "POST" and f["user_id"] == ["123"] and f["file_ids"] == ["11,22,33"]
            assert f["ignore_warn"] == ["1"] and f["is_asc"] == ["0"] and f["order"] == ["file_size"]
            return httpx.Response(200, json={"state": True, "data": {
                "share_code": "abc", "share_url": "https://115cdn.com/s/abc", "receive_code": "zef1"}})
        if request.url.path == "/share/updateshare":
            assert f["share_code"] == ["abc"] and f["share_duration"] == ["-1"] and f["format"] == ["json"]
            assert f["receive_code"] == ["1a2b"]
            return httpx.Response(200, json={"state": True, "data": {"share_code": "abc", "receive_code": "1a2b"}})
        assert request.url.path == "/share/slist"
        assert p == {"offset": "0", "limit": "500", "show_cancel_share": "1", "share_state": "0", "format": "json"}
        # 列表条目只在含隐藏文件时带 have_vio_file=1，不带 = 不含
        return httpx.Response(200, json={"state": True, "count": 2, "list": [{"share_code": "a"},
                                                                               {"share_code": "b", "have_vio_file": 1}]})

    c = make_client(tmp_path, handler)
    assert c.share_send(["11", "22", "33"])["share_code"] == "abc"
    assert c.share_update("abc", "1a2b")["receive_code"] == "1a2b"
    d = c.share_list(0)
    assert d["count"] == 2 and [i["share_code"] for i in d["items"]] == ["a", "b"]
    assert [i["have_vio_file"] for i in d["items"]] == [0, 1]


def test_share_edge_cases(tmp_path):
    def handler(request):
        assert "receive_code" not in form_of(request)  # 留空 = 不传，保留 115 生成的提取码
        return httpx.Response(200, json={"state": True, "data": {"share_url": "x"}})
    assert make_client(tmp_path, handler).share_update("abc") == {"share_url": "x"}
    # share/send 的响应里没有 share_code → 当作失败
    with pytest.raises(client115.ApiError115):
        make_client(tmp_path, lambda r: httpx.Response(200, json={"state": True, "data": {"foo": 1}})).share_send(["1"])


def test_share_cancel_request_shape(tmp_path):
    """取消分享：updateshare action=cancel（115 网页上「取消」的请求形状）。"""
    def handler(request):
        assert request.url.path == "/share/updateshare" and request.method == "POST"
        assert form_of(request) == {"share_code": ["abc"], "action": ["cancel"], "format": ["json"]}
        return httpx.Response(200, json={"state": True})
    assert make_client(tmp_path, handler).share_cancel("abc") == {"state": True}
    with pytest.raises(client115.ApiError115):
        make_client(tmp_path, lambda r: httpx.Response(200, json={"state": False, "error": "分享不存在"})).share_cancel("abc")


def test_share_fields_fills_link_from_code():
    """updateshare 的响应里没有 share_url：链接 = 前缀 + 分享码，缺了按分享码补；115 给了就用 115 的；
    连分享码都没有（updateshare 的响应就是这样）就不补，免得拼出个空链接盖掉已有的。"""
    assert client115.share_fields({"share_code": "abc"})["share_url"] == "https://115cdn.com/s/abc"
    assert client115.share_fields({"share_code": "abc", "share_url": "https://115cdn.com/s/abc?password=1a2b"})["share_url"] \
        == "https://115cdn.com/s/abc?password=1a2b"
    assert client115.share_fields({"share_ex_time": -1})["share_url"] == ""
    # share/send 的大小字段叫 total_size，slist 叫 file_size
    assert client115.share_fields({"share_code": "abc", "total_size": 5})["file_size"] == 5
    assert client115.share_fields({"share_code": "abc", "total_size": 5, "file_size": 7})["file_size"] == 7


def test_list_entries_requests_files_and_folders(tmp_path):
    def handler(request):
        p = dict(request.url.params)
        assert p["nf"] == "0" and p["limit"] == "1150"
        return httpx.Response(200, json={"state": True, "cid": 5, "count": 2, "offset": 0,
                                         "data": [{"cid": "9", "n": "dir", "pid": "5", "fc": "0"},
                                                  {"cid": "8", "n": "file.pdf", "pid": "5", "fc": "1"}],
                                         "path": [{"cid": "5", "name": "x"}]})
    d = make_client(tmp_path, handler).list_entries("5", 0, 1150)
    assert [(i["name"], i["is_dir"]) for i in d["items"]] == [("dir", True), ("file.pdf", False)]


def test_state_false_maps_to_api_error(tmp_path):
    c = make_client(tmp_path, lambda r: httpx.Response(200, json={"state": False, "errtype": "x", "errcode": 9, "error": "链接无效"}))
    with pytest.raises(client115.ApiError115) as ei:
        c.list_tasks(1, 10)
    assert not isinstance(ei.value, client115.LoginExpired)
    assert "链接无效" in str(ei.value) and ei.value.errcode == 9


def test_login_expired(tmp_path):
    c = make_client(tmp_path, lambda r: httpx.Response(200, json={"state": False, "errno": 40101032, "error": "请重新登录"}))
    with pytest.raises(client115.LoginExpired):
        c.list_tasks(1, 10)


def test_share_restricted(tmp_path):
    """账号被限制分享（实测 errno 4200040 + 这句文案）是账号级的：单独一种异常（仍是 ApiError115），
    调用方第一次遇到就中止。错误码和文案任一命中即可。"""
    body = {"state": False, "error": "你已被限制分享，如有疑问请联系客服", "errno": 4200040, "errtype": ""}
    c = make_client(tmp_path, lambda r: httpx.Response(200, json=body))
    with pytest.raises(client115.ShareRestricted) as ei:
        c.share_send(["11"])
    assert isinstance(ei.value, client115.ApiError115) and not isinstance(ei.value, client115.LoginExpired)
    assert (ei.value.message, ei.value.errno, ei.value.errtype) == (body["error"], 4200040, "")
    for only in ({"error": "稍后再试"}, {"errno": 9}):  # 只有错误码 / 只有文案
        c = make_client(tmp_path, lambda r, b={**body, **only}: httpx.Response(200, json=b))
        with pytest.raises(client115.ShareRestricted):
            c.share_send(["11"])
    c = make_client(tmp_path, lambda r: httpx.Response(200, json={"state": False, "errno": 9, "error": "文件违规"}))
    with pytest.raises(client115.ApiError115) as ei:
        c.share_send(["11"])
    assert not isinstance(ei.value, client115.ShareRestricted)  # 都不命中 = 普通错误


def test_non_json_response(tmp_path):
    c = make_client(tmp_path, lambda r: httpx.Response(502, text="bad gateway"))
    with pytest.raises(client115.ApiError115):
        c.list_tasks(1, 10)


def test_list_folders_parses_items_and_path(tmp_path):
    def handler(request):
        p = dict(request.url.params)
        assert p["cid"] == "77" and p["nf"] == "1" and p["offset"] == "115"
        return httpx.Response(200, json={"state": True, "cid": 77, "count": 300, "offset": 115,
                                         "data": [{"cid": "1", "n": "A", "pid": "77"}, {"cid": "2", "n": "B"}],
                                         "path": [{"cid": "0", "name": "根目录"}, {"cid": "77", "name": "当前"}]})
    d = make_client(tmp_path, handler).list_folders("77", 115, 115)
    assert d["count"] == 300 and d["cid"] == "77"
    assert d["items"] == [{"cid": "1", "name": "A", "pid": "77", "is_dir": True},
                          {"cid": "2", "name": "B", "pid": "", "is_dir": True}]
    assert [p["name"] for p in d["path"]] == ["根目录", "当前"]
