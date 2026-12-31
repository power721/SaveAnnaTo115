"""FastAPI 应用：静态页面 + /api。"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import client115, config, db, queries, saveanna, services
from .schemas import (
    ExportSelectedRequest,
    PreviewRequest,
    ShareMarkClaimedRequest,
    SharePreviewRequest,
    ShareRebuildPreviewRequest,
    ShareRebuildRequest,
    ShareRequest,
    ShareSinglePreviewRequest,
    ShareSingleRequest,
    SettingsRequest,
    SubmitRequest,
)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
_client: client115.Client115 | None = None


def get_client() -> client115.Client115:
    global _client
    if _client is None:
        _client = client115.Client115()
    return _client


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    with closing(db.connect()) as conn:
        settings = db.meta_get_json(conn, "user_settings", {})
    _apply_settings(settings)
    # 首次启动且库为空时自动拉一次种子数据；失败不影响启动，用户可在页面上手动同步
    with closing(db.connect()) as conn:
        if db.torrents_count(conn) == 0:
            try:
                saveanna.sync_saveanna(conn)
            except Exception as e:  # noqa: BLE001
                print(f"[startup] 自动同步种子数据失败：{e}")
    yield
    if _client is not None:
        _client.close()


class _NoHeuristicCache:
    """首页和静态文件：不让浏览器按启发式缓存（没有 Cache-Control 时它会直接用旧副本，更新后要强制刷新才看得到新页面），
    改为每次带 ETag 协商——没变 304，变了重新下载。"""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not (scope["path"] == "/" or scope["path"].startswith("/static/")):
            await self.app(scope, receive, send)
            return

        async def send_no_cache(message: Message) -> None:
            if message["type"] == "http.response.start":
                MutableHeaders(scope=message)["cache-control"] = "no-cache"
            await send(message)

        await self.app(scope, receive, send_no_cache)


app = FastAPI(title="SaveAnna × 115", version="0.1.0", lifespan=lifespan)
app.add_middleware(_NoHeuristicCache)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _apply_settings(settings: dict) -> None:
    base_url = settings.get("saveanna_url")
    if base_url:
        config.SAVEANNA_DATA_URL = f"{base_url.rstrip('/')}/save-progress/data.json"
    elif settings.get("saveanna_data_url"):
        legacy_url = settings["saveanna_data_url"]
        parsed = urlsplit(legacy_url)
        config.SAVEANNA_DATA_URL = f"{parsed.scheme}://{parsed.netloc}/save-progress/data.json"
    config.PAGE_DELAY = float(settings.get("page_delay", config.PAGE_DELAY))
    config.BATCH_DELAY = float(settings.get("batch_delay", config.BATCH_DELAY))
    config.SHARE_DELAY = float(settings.get("share_delay", config.SHARE_DELAY))
    config.SHARE_DAILY_LIMIT = int(settings.get("share_daily_limit", config.SHARE_DAILY_LIMIT))
    config.WP_PATH_ID = settings.get("wp_path_id", config.WP_PATH_ID)
    config.SHARE_CODE = settings.get("share_code", config.SHARE_CODE)
    config.DEFAULT_PAGE_SIZE = int(settings.get("page_size", config.DEFAULT_PAGE_SIZE))
    config.SHARE_BATCH = int(settings.get("share_batch", config.SHARE_BATCH))


@app.get("/api/settings")
def get_settings() -> dict:
    with closing(db.connect()) as conn:
        settings = db.meta_get_json(conn, "user_settings", {})
    values = {
        "saveanna_url": config.SAVEANNA_DATA_URL.removesuffix("/save-progress/data.json").rstrip("/"),
        "page_delay": config.PAGE_DELAY,
        "batch_delay": config.BATCH_DELAY,
        "share_delay": config.SHARE_DELAY,
        "share_daily_limit": config.SHARE_DAILY_LIMIT,
        "wp_path_id": config.WP_PATH_ID,
        "share_code": config.SHARE_CODE,
        "page_size": config.DEFAULT_PAGE_SIZE,
        "share_batch": config.SHARE_BATCH,
        "has_cookie": config.COOKIE_FILE.is_file() and config.COOKIE_FILE.stat().st_size > 0,
    }
    values.update({key: settings[key] for key in values if key in settings})
    return values


@app.put("/api/settings")
def put_settings(req: SettingsRequest) -> dict:
    url = req.saveanna_url.strip().rstrip("/")
    parsed_url = urlsplit(url)
    if parsed_url.scheme not in {"http", "https"} or not parsed_url.netloc or parsed_url.path or parsed_url.query or parsed_url.fragment:
        raise HTTPException(400, "SaveAnna 网站地址需填写 http:// 或 https:// 开头的主机地址")
    code = _share_code(req.share_code)
    settings = {
        "saveanna_url": url,
        "page_delay": req.page_delay,
        "batch_delay": req.batch_delay,
        "share_delay": req.share_delay,
        "share_daily_limit": req.share_daily_limit,
        "wp_path_id": req.wp_path_id.strip(),
        "share_code": code,
        "page_size": req.page_size,
        "share_batch": req.share_batch,
    }
    if req.cookie is not None and req.cookie.strip():
        config.COOKIE_FILE.parent.mkdir(parents=True, exist_ok=True)
        config.COOKIE_FILE.write_text(req.cookie.strip() + "\n", encoding="utf-8")
    with closing(db.connect()) as conn:
        db.meta_set(conn, {"user_settings": json.dumps(settings, ensure_ascii=False)})
    _apply_settings(settings)
    return get_settings()


def _http_error(e: Exception) -> HTTPException:
    """把 115 / 网络相关异常映射成带可读信息的 HTTP 错误。"""
    if isinstance(e, services.Busy):
        return HTTPException(409, str(e))
    if isinstance(e, client115.CookieError):
        return HTTPException(400, str(e))
    if isinstance(e, client115.ApiError115):
        code = 401 if isinstance(e, client115.LoginExpired) else 502
        return HTTPException(code, str(e))
    if isinstance(e, httpx.HTTPError):
        return HTTPException(502, f"网络请求失败：{e}")
    return HTTPException(500, str(e))


@app.get("/")
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/meta")
def get_meta() -> dict:
    with closing(db.connect()) as conn:
        m = queries.meta(conn)
    m["now"] = int(time.time())
    return m


@app.get("/api/stats")
def get_stats() -> dict:
    with closing(db.connect()) as conn:
        return queries.stats(conn)


def _query(danger: str | None, domain: list[str], source: str | None, status: str | None,
           unsaved: bool, share: str | None, q: str | None, sort: str, page: int, page_size: int) -> queries.TorrentQuery:
    domains = [d.strip() for item in domain for d in item.split(",") if d.strip()]
    return queries.TorrentQuery(danger=danger or None, domains=domains, source=source or None,
                                status=status or None, unsaved=unsaved, share=share or None, q=q,
                                sort=sort or "default", page=max(1, page), page_size=page_size)


@app.get("/api/torrents")
def get_torrents(danger: str | None = None, domain: list[str] = Query(default=[]),
                 source: str | None = None, status: str | None = None, unsaved: bool = False,
                 share: str | None = None, q: str | None = None, sort: str = "default", page: int = 1,
                 page_size: int = 100) -> dict:
    with closing(db.connect()) as conn:
        return queries.list_torrents(conn, _query(danger, domain, source, status, unsaved, share, q, sort, page, page_size))


@app.get("/api/torrents/ids")
def get_torrent_ids(danger: str | None = None, domain: list[str] = Query(default=[]),
                    source: str | None = None, status: str | None = None, unsaved: bool = False,
                    share: str | None = None, q: str | None = None, sort: str = "default") -> dict:
    with closing(db.connect()) as conn:
        ids = queries.torrent_ids(conn, _query(danger, domain, source, status, unsaved, share, q, sort, 1, 1))
    return {"count": len(ids), "ids": ids}


@app.get("/api/export")
def export_filtered(danger: str | None = None, domain: list[str] = Query(default=[]),
                    source: str | None = None, status: str | None = None, unsaved: bool = False,
                    share: str | None = None, q: str | None = None, sort: str = "default") -> StreamingResponse:
    with closing(db.connect()) as conn:
        data = queries.export_torrents(conn, _query(danger, domain, source, status, unsaved, share, q, sort, 1, 1))
    return _download(data)


@app.post("/api/export")
def export_selected(req: ExportSelectedRequest) -> StreamingResponse:
    with closing(db.connect()) as conn:
        data = queries.export_torrents(conn, btih_list=req.btih)
    return _download(data)


def _download(data: dict) -> StreamingResponse:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    body = json.dumps(data, ensure_ascii=False, indent=2)

    def gen() -> Iterator[bytes]:
        yield body.encode("utf-8")

    return StreamingResponse(gen(), media_type="application/json", headers={
        "Content-Disposition": f'attachment; filename="saveanna-{stamp}.json"',
    })


@app.post("/api/sync/saveanna")
def do_sync_saveanna() -> dict:
    try:
        with services.exclusive(), closing(db.connect()) as conn:
            return saveanna.sync_saveanna(conn)
    except Exception as e:  # noqa: BLE001
        raise _http_error(e) from e


@app.post("/api/sync/115")
def do_sync_115(page_size: int = Query(default=config.DEFAULT_PAGE_SIZE),
                max_pages: int = Query(default=config.DEFAULT_MAX_PAGES),
                auto: bool = True, full: bool = False) -> dict:
    try:
        with closing(db.connect()) as conn:
            return services.sync_115(conn, get_client(), page_size, max_pages, auto, full=full)
    except Exception as e:  # noqa: BLE001
        raise _http_error(e) from e


@app.post("/api/submit/preview")
def preview_submit(req: PreviewRequest) -> dict:
    with closing(db.connect()) as conn:
        c = services.classify(conn, req.btih)
    return {"new": len(c["new"]), "retry": len(c["retry"]), "skipped": c["skipped"],
            "unknown": c["unknown"], "total": len(c["new"]) + len(c["retry"])}


@app.post("/api/submit")
def submit(req: SubmitRequest) -> StreamingResponse:
    def gen() -> Iterator[str]:
        with closing(db.connect()) as conn:
            try:
                for event in services.submit_stream(conn, get_client(), req.btih, req.wp_path_id):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            except Exception as e:  # noqa: BLE001
                yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/folders")
def list_folders(cid: str = "0", offset: int = 0, limit: int = 115) -> dict:
    if not cid.isdigit():
        raise HTTPException(400, "cid 必须是数字")
    try:
        return get_client().list_folders(cid, max(0, offset), config.clamp(limit, 1, 1150))
    except Exception as e:  # noqa: BLE001
        raise _http_error(e) from e


@app.get("/api/account")
def get_account(refresh: bool = False) -> dict:
    try:
        return services.account_info(get_client(), refresh=refresh)
    except Exception as e:  # noqa: BLE001
        raise _http_error(e) from e


@app.get("/api/logs")
def get_logs(limit: int = 200, run_id: str | None = None) -> dict:
    with closing(db.connect()) as conn:
        limit = config.clamp(limit, 1, 2000)
        if run_id:
            rows = conn.execute("SELECT * FROM action_logs WHERE run_id = ? ORDER BY id DESC LIMIT ?",
                                (run_id, limit)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM action_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return {"count": len(rows), "items": [dict(r) for r in rows]}


# ---- 链接分享 ----------------------------------------------------------------

@app.post("/api/share/preview")
def preview_share(req: SharePreviewRequest) -> dict:
    """预演（只读）：可分享的种子数、将创建的分享及每个的种子数、按目录的分组、被排除的任务。"""
    try:
        with closing(db.connect()) as conn:
            return services.share_preview(conn, get_client(), req.per_share)
    except Exception as e:  # noqa: BLE001
        raise _http_error(e) from e


def _btih_list(ids: list[str]) -> list[str]:
    """校验并规范化 info_hash 列表（小写、去重、保持顺序）。"""
    out: list[str] = []
    for h in ids:
        h = h.strip().lower()
        if not re.fullmatch(r"[0-9a-f]{40}", h):
            raise HTTPException(400, "info_hash 无效")
        if h not in out:
            out.append(h)
    return out


def _share_code(code: str) -> str:
    """校验提取码：留空（沿用 115 自动生成的）或 4 位字母 / 数字。"""
    code = (code or "").strip()
    if code and not re.fullmatch(r"[A-Za-z0-9]{4}", code):
        raise HTTPException(400, "提取码需为 4 位字母或数字（留空则沿用 115 自动生成的）")
    return code


@app.post("/api/share")
def share(req: ShareRequest) -> StreamingResponse:
    code = _share_code(req.receive_code)

    def gen() -> Iterator[str]:
        with closing(db.connect()) as conn:
            try:
                for event in services.share_stream(conn, get_client(), code, req.per_share):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            except Exception as e:  # noqa: BLE001
                yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.post("/api/shares/single/preview")
def preview_share_single(req: ShareSinglePreviewRequest) -> dict:
    """预演（只读库，不碰 115）：选中的种子里多少个可以单独分享、多少个跳过及原因。"""
    ids = _btih_list(req.btih)
    with closing(db.connect()) as conn:
        return services.preview_single(conn, ids)


@app.post("/api/shares/single")
def share_single(req: ShareSingleRequest) -> StreamingResponse:
    """为选中的每个种子各创建一个分享（列表每行的「创建分享」和「逐个分享选中」共用），NDJSON 事件流。"""
    ids = _btih_list(req.btih)
    code = _share_code(req.receive_code)

    def gen() -> Iterator[str]:
        with closing(db.connect()) as conn:
            try:
                for event in services.share_single_stream(conn, get_client(), ids, code):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            except Exception as e:  # noqa: BLE001
                yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def _share_key(code: str) -> str:
    """校验分享码（留空 = 全部含隐藏文件的分享）。"""
    code = (code or "").strip()
    if code and not re.fullmatch(r"[A-Za-z0-9]+", code):
        raise HTTPException(400, "分享码无效")
    return code


@app.post("/api/shares/rebuild/preview")
def preview_share_rebuild(req: ShareRebuildPreviewRequest) -> dict:
    """预演（只读库，不碰 115）：含隐藏文件的分享里的种子，多少个可以各建一个单独分享。"""
    code = _share_key(req.share_code)
    with closing(db.connect()) as conn:
        return services.preview_rebuild(conn, code or None)


@app.post("/api/shares/rebuild")
def rebuild_shares(req: ShareRebuildRequest) -> StreamingResponse:
    """把含隐藏文件的分享里的种子逐个单独重建分享，NDJSON 事件流（同 /api/shares/single）。"""
    key, code = _share_key(req.share_code), _share_code(req.receive_code)

    def gen() -> Iterator[str]:
        with closing(db.connect()) as conn:
            try:
                for event in services.rebuild_stream(conn, get_client(), key or None, code):
                    yield json.dumps(event, ensure_ascii=False) + "\n"
            except Exception as e:  # noqa: BLE001
                yield json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False) + "\n"

    return StreamingResponse(gen(), media_type="application/x-ndjson",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.get("/api/shares")
def get_shares() -> dict:
    with closing(db.connect()) as conn:
        return queries.list_shares(conn)


@app.post("/api/shares/mark-claimed")
def mark_shares_claimed(req: ShareMarkClaimedRequest) -> dict:
    """把所选或全部正常、无隐藏文件的分享标记为已认领。"""
    if not req.all_claimable and not req.share_codes:
        raise HTTPException(400, "请选择要标记的分享")
    codes = []
    if not req.all_claimable:
        for code in req.share_codes:
            code = _share_key(code)
            if not code:
                raise HTTPException(400, "分享码无效")
            codes.append(code)
    with closing(db.connect()) as conn:
        count = db.mark_shares_claimed(conn, None if req.all_claimable else codes)
    return {"marked": count}


@app.post("/api/shares/refresh")
def refresh_shares() -> dict:
    """从 115 刷新本工具创建的分享的状态和「含隐藏文件」标记（只读 115）。只在用户点击时调用，不自动轮询。"""
    try:
        with closing(db.connect()) as conn:
            result = services.refresh_shares(conn, get_client())
            return {**result, "shares": queries.list_shares(conn)}
    except Exception as e:  # noqa: BLE001
        raise _http_error(e) from e


@app.get("/api/shares/{share_code}/torrents")
def get_share_torrents(share_code: str) -> dict:
    if not re.fullmatch(r"[A-Za-z0-9]+", share_code):
        raise HTTPException(400, "分享码无效")
    with closing(db.connect()) as conn:
        return queries.share_torrents(conn, share_code)


def _plain(body: str, filename: str | None = None) -> StreamingResponse:
    """纯文本响应；给了文件名则作为附件下载。"""
    def gen() -> Iterator[bytes]:
        yield body.encode("utf-8")
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'} if filename else {}
    return StreamingResponse(gen(), media_type="text/plain; charset=utf-8", headers=headers)


@app.get("/api/shares/text")
def get_shares_text(download: bool = False) -> StreamingResponse:
    """全部有效分享的提交文本（SaveAnna「批量上传」用）：链接、提取码、包含的种子清单。"""
    with closing(db.connect()) as conn:
        body = queries.share_text(conn)
    return _plain(body, f"saveanna-shares-{time.strftime('%Y%m%d-%H%M%S')}.txt" if download else None)


@app.get("/api/shares/{share_code}/text")
def get_share_text(share_code: str) -> StreamingResponse:
    """单个分享的提交文本。"""
    if not re.fullmatch(r"[A-Za-z0-9]+", share_code):
        raise HTTPException(400, "分享码无效")
    with closing(db.connect()) as conn:
        body = queries.share_text(conn, share_code)
    return _plain(body)
