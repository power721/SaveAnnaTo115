"""115 Web API 薄客户端：只覆盖本工具用到的几个接口。

- cookie 从文件读取，每次请求前重新读取，更新文件即生效，无需重启。
- 写接口（删除、添加）需要 ``sign``/``time``，由 ``GET 115.com/?ct=clouddownload&ac=space``
  获取，无需本地计算。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import httpx

from . import config

CD_WEB = "https://clouddownload.115.com/web/"
SIGN_URL = "https://115.com/"
FILES_URL = "https://webapi.115.com/files"
NAV_URL = "https://my.115.com/"
INDEX_URL = "https://115.com/index.php"
SHARE_URL = "https://webapi.115.com/share"
# 目录列表固定参数：nf=1 只列文件夹，stdir=1 返回面包屑 path
FOLDER_PARAMS: dict[str, str] = {
    "aid": "1", "type": "0", "show_dir": "1", "fc_mix": "0", "natsort": "1",
    "count_folders": "1", "format": "json", "o": "user_ptime", "asc": "0",
    "nf": "1", "custom_order": "1", "stdir": "1",
}
REQUIRED_COOKIES = ("UID", "CID", "SEID")


class CookieError(Exception):
    """cookie 文件缺失、为空或缺少必要项。"""


class ApiError115(Exception):
    """115 返回 ``state=false`` 或响应异常。"""

    def __init__(self, action: str, message: str, errtype: Any = None, errcode: Any = None,
                 errno: Any = None):
        super().__init__(f"115 {action} 失败：{message}")
        self.action = action
        self.message = message
        self.errtype = errtype
        self.errcode = errcode
        self.errno = errno


class LoginExpired(ApiError115):
    """cookie 失效，需要重新登录并更新 cookie 文件。"""


class ShareRestricted(ApiError115):
    """115 限制了这个账号的分享。实测响应：

    ``{"state":false,"error":"你已被限制分享，如有疑问请联系客服","errno":4200040,"errtype":""}``

    是账号级的：之后每次 share/send 都会被拒，和具体文件无关，调用方第一次遇到就该中止。
    """


def parse_cookie(text: str) -> dict[str, str]:
    """解析 ``k=v; k=v`` 形式的 cookie 文本（也兼容换行分隔和 ``Cookie:`` 前缀）。"""
    text = text.strip()
    if text.lower().startswith("cookie:"):
        text = text[7:]
    jar: dict[str, str] = {}
    for part in re.split(r"[;\n]+", text):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            jar[k.strip()] = v.strip()
    return jar


def uid_from_cookie(jar: dict[str, str]) -> str:
    """写接口需要的 uid 是 ``UID`` cookie 下划线前的数字部分。"""
    return jar.get("UID", "").split("_", 1)[0]


def share_fields(d: dict) -> dict:
    """把 115 分享接口里的一个分享（shareinfo 的 data 或 slist 的一条）整理成统一字段。

    ``share/updateshare`` 的响应里没有 ``share_url``：链接就是前缀加分享码，缺了按分享码补上（没有分享码就不补）。
    """
    def integer(key: str) -> int:
        try:
            return int(d.get(key) or 0)
        except (TypeError, ValueError):
            return 0
    code = str(d.get("share_code") or "")
    return {
        "share_code": code,
        "share_url": str(d.get("share_url") or "") or (config.SHARE_LINK_BASE + code if code else ""),
        "receive_code": str(d.get("receive_code") or ""),
        "share_duration": integer("share_duration"),
        "share_ex_time": integer("share_ex_time"),
        "share_state": integer("share_state"),
        "share_state_text": str(d.get("share_state_text") or ""),
        "share_title": str(d.get("share_title") or ""),
        "folder_count": integer("folder_count"),
        "file_size": integer("file_size") or integer("total_size"),  # share/send 叫 total_size，slist 叫 file_size
        "have_vio_file": integer("have_vio_file"),  # slist 只在含隐藏文件时带（= 1），不带 = 不含
        "create_time": integer("create_time"),
    }


def _check(resp: httpx.Response, action: str) -> dict:
    try:
        body = resp.json()
    except ValueError:
        raise ApiError115(action, f"HTTP {resp.status_code}，响应不是 JSON") from None
    if not isinstance(body, dict):
        raise ApiError115(action, "响应格式异常")
    if body.get("state"):
        return body
    message = str(body.get("error") or body.get("msg") or body.get("errtype") or "未知错误")
    err = ApiError115(action, message, body.get("errtype"), body.get("errcode"),
                      body.get("errno", body.get("errNo")))
    if body.get("errno") == 40101032 or "登录" in message:
        raise LoginExpired(err.action, f"Cookie 已失效，请重新登录 115 后更新 cookie 文件（{message}）",
                           err.errtype, err.errcode, err.errno) from err
    if body.get("errno") == 4200040 or "已被限制分享" in message:  # 错误码为准，文案兜底
        raise ShareRestricted(err.action, message, err.errtype, err.errcode, err.errno) from err
    raise err


class Client115:
    def __init__(self, cookie_file: Path | str | None = None,
                 transport: httpx.BaseTransport | None = None):
        self.cookie_file = Path(cookie_file) if cookie_file is not None else config.COOKIE_FILE
        self._http = httpx.Client(timeout=30.0, transport=transport, follow_redirects=True)

    def close(self) -> None:
        self._http.close()

    # ---- cookie ----------------------------------------------------------
    def _jar(self) -> dict[str, str]:
        if not self.cookie_file.exists():
            raise CookieError(f"cookie 文件不存在：{self.cookie_file}")
        jar = parse_cookie(self.cookie_file.read_text(encoding="utf-8"))
        if not all(jar.get(k) for k in REQUIRED_COOKIES):
            missing = [k for k in REQUIRED_COOKIES if not jar.get(k)]
            raise CookieError(f"cookie 文件缺少必要项：{', '.join(missing)}")
        return jar

    def cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self._jar().items())

    def uid(self) -> str:
        return uid_from_cookie(self._jar())

    # ---- 底层请求 ----------------------------------------------------------
    def _headers(self) -> dict[str, str]:
        return {
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7",
            "Origin": "https://115.com",
            "Referer": "https://115.com/",
            "User-Agent": config.UA,
            "Cookie": self.cookie_header(),
        }

    def _get(self, url: str, params: dict, action: str) -> dict:
        return _check(self._http.get(url, params=params, headers=self._headers()), action)

    def _post_empty(self, url: str, params: dict, action: str) -> dict:
        headers = {**self._headers(), "Content-Type": "application/x-www-form-urlencoded"}
        return _check(self._http.post(url, params=params, content=b"", headers=headers), action)

    def _post_form(self, url: str, params: dict, data: dict, action: str) -> dict:
        headers = {**self._headers(),
                   "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"}
        return _check(self._http.post(url, params=params, data=data, headers=headers), action)

    # ---- 离线下载接口 --------------------------------------------------------
    def list_tasks(self, page: int, page_size: int, stat: int | None = None) -> dict:
        """任务列表（无需 sign）。返回含 tasks / count / page_count / quota / total。

        ``stat`` 按状态过滤：12 = 下载中 + 等待中，9 = 失败 + 违规，11 = 下载成功。
        """
        params: dict[str, Any] = {"ac": "task_lists", "page": page, "page_size": page_size}
        if stat is not None:
            params["stat"] = stat
        return self._post_empty(CD_WEB, params, "task_lists")

    def get_sign(self) -> tuple[str, int]:
        """写接口需要的 (sign, time)。"""
        d = self._get(SIGN_URL, {"ct": "clouddownload", "ac": "space"}, "space")
        try:
            return str(d["sign"]), int(d["time"])
        except (KeyError, TypeError, ValueError):
            raise ApiError115("space", "响应缺少 sign/time") from None

    def delete_tasks(self, hashes: list[str], sign: str, time: int) -> dict:
        """删除离线任务（flag=0：只删任务，不删已下载的文件）。"""
        data: dict[str, Any] = {"sign": sign, "time": time, "uid": self.uid(), "flag": 0}
        data.update({f"hash[{i}]": h for i, h in enumerate(hashes)})
        return self._post_form(CD_WEB, {"ac": "task_del"}, data, "task_del")

    def add_tasks(self, urls: list[str], wp_path_id: str, sign: str, time: int) -> dict:
        """添加离线任务，一次最多 config.ADD_BATCH 条。wp_path_id 为空则用 115 默认目录。"""
        data: dict[str, Any] = {"sign": sign, "time": time, "uid": self.uid(), "savepath": ""}
        if wp_path_id:
            data["wp_path_id"] = wp_path_id
        data.update({f"url[{i}]": u for i, u in enumerate(urls)})
        return self._post_form(CD_WEB, {"ac": "add_task_urls"}, data, "add_task_urls")

    # ---- 目录接口 ----------------------------------------------------------
    def _list(self, cid: str | int, offset: int, limit: int, nf: str) -> dict:
        params = {**FOLDER_PARAMS, "nf": nf, "cid": str(cid), "offset": int(offset), "limit": int(limit)}
        d = self._get(FILES_URL, params, "files")
        items = [{"cid": str(it.get("cid") or ""), "name": str(it.get("n") or ""),
                  "pid": str(it.get("pid") or ""), "is_dir": str(it.get("fc", "0")) == "0"}
                 for it in (d.get("data") or [])]
        path = [{"cid": str(p.get("cid") or ""), "name": str(p.get("name") or "")}
                for p in (d.get("path") or [])]
        return {
            "cid": str(d.get("cid", cid)),
            "count": int(d.get("count") or 0),
            "offset": int(d.get("offset") or offset),
            "limit": int(limit),
            "path": path,
            "items": items,
        }

    def list_folders(self, cid: str | int = 0, offset: int = 0, limit: int = 115) -> dict:
        """列出 cid 下的子文件夹（仅文件夹），附带面包屑路径。"""
        return self._list(cid, offset, limit, "1")

    def list_entries(self, cid: str | int = 0, offset: int = 0, limit: int = 1150) -> dict:
        """列出 cid 下的所有条目（文件 + 文件夹）。"""
        return self._list(cid, offset, limit, "0")

    def folder_name(self, cid: str | int) -> str:
        """目录名（取面包屑最后一节）。"""
        path = self.list_folders(cid, 0, 1)["path"]
        return path[-1]["name"] if path else str(cid)

    def move_files(self, fids: list[str], pid: str | int) -> dict:
        """把文件 / 文件夹（fid）移动到目录 pid。"""
        data: dict[str, Any] = {"pid": str(pid), "format": "json"}
        data.update({f"fid[{i}]": str(f) for i, f in enumerate(fids)})
        return self._post_form(FILES_URL + "/move", {}, data, "files/move")

    # ---- 链接分享 ----------------------------------------------------------
    def share_send(self, file_ids: list[str]) -> dict:
        """创建分享，返回其中的分享信息（share_code 等）。同一批条目必须在同一个目录下。"""
        data = {"user_id": self.uid(), "file_ids": ",".join(str(f) for f in file_ids),
                "ignore_warn": "1", "is_asc": "0", "order": "file_size"}
        d = self._post_form(SHARE_URL + "/send", {}, data, "share/send")
        payload = d["data"] if isinstance(d.get("data"), dict) else d
        if not payload.get("share_code"):
            raise ApiError115("share/send", "响应里没有 share_code")
        return payload

    def share_update(self, share_code: str, receive_code: str = "",
                     share_duration: int = config.SHARE_DURATION) -> dict:
        """修改分享配置：默认改为长期有效。receive_code 留空则不传，保留 115 生成的提取码。"""
        data: dict[str, Any] = {"share_code": share_code, "share_duration": share_duration, "format": "json"}
        if receive_code:
            data["receive_code"] = receive_code
        d = self._post_form(SHARE_URL + "/updateshare", {}, data, "share/updateshare")
        return d["data"] if isinstance(d.get("data"), dict) else d

    def share_cancel(self, share_code: str) -> dict:
        """取消分享（链接失效，文件不动）：updateshare action=cancel。"""
        data = {"share_code": share_code, "action": "cancel", "format": "json"}
        d = self._post_form(SHARE_URL + "/updateshare", {}, data, "share/updateshare")
        return d["data"] if isinstance(d.get("data"), dict) else d

    def share_list(self, offset: int = 0, limit: int = 500) -> dict:
        """自己的全部分享（含已取消的）：{"count": 总数, "items": [分享信息...]}。一页最多 500 条。

        条目里的 ``have_vio_file`` 只在分享含对匿名访客隐藏的文件时出现（= 1），不带就是不含：状态和这个标记
        都从这里取，不要逐个调 share/snap（连续几十次就会被 115 限流，HTTP 405 持续数分钟）。
        """
        d = self._get(SHARE_URL + "/slist", {"offset": offset, "limit": limit, "show_cancel_share": 1,
                                              "share_state": 0, "format": "json"}, "share/slist")
        items = [share_fields(it) for it in (d.get("list") or []) if isinstance(it, dict)]
        return {"count": int(d.get("count") or 0), "offset": offset, "limit": limit, "items": items}

    # ---- 账号与空间 ----------------------------------------------------------
    def user_info(self) -> dict:
        """账号信息：user_name（昵称）、user_id、face（头像）、vip 等。"""
        d = self._get(NAV_URL, {"ct": "ajax", "ac": "nav"}, "nav")
        data = d.get("data")
        if not isinstance(data, dict):
            raise ApiError115("nav", "响应缺少 data")
        return data

    def storage_info(self) -> dict:
        """网盘空间统计（字节）。键 "1" 为网盘：total / size_used / size_remain。"""
        resp = self._http.get(INDEX_URL, params={"ct": "ajax", "ac": "get_storage_info"},
                              headers=self._headers())
        try:
            body = resp.json()
        except ValueError:
            raise ApiError115("get_storage_info", f"HTTP {resp.status_code}，响应不是 JSON") from None
        if resp.status_code != 200 or not isinstance(body, dict) or "1" not in body:
            raise ApiError115("get_storage_info", f"HTTP {resp.status_code}，响应格式异常：{str(body)[:120]}")
        return body
