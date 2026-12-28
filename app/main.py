"""FastAPI 应用：静态页面 + /api。"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from contextlib import asynccontextmanager, closing
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from . import client115, config, db, queries, saveanna, services
from .schemas import ExportSelectedRequest, PreviewRequest, SubmitRequest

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


app = FastAPI(title="SaveAnna × 115", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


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
           unsaved: bool, q: str | None, sort: str, page: int, page_size: int) -> queries.TorrentQuery:
    domains = [d.strip() for item in domain for d in item.split(",") if d.strip()]
    return queries.TorrentQuery(danger=danger or None, domains=domains, source=source or None,
                                status=status or None, unsaved=unsaved, q=q, sort=sort or "default",
                                page=max(1, page), page_size=page_size)


@app.get("/api/torrents")
def get_torrents(danger: str | None = None, domain: list[str] = Query(default=[]),
                 source: str | None = None, status: str | None = None, unsaved: bool = False,
                 q: str | None = None, sort: str = "default", page: int = 1,
                 page_size: int = 100) -> dict:
    with closing(db.connect()) as conn:
        return queries.list_torrents(conn, _query(danger, domain, source, status, unsaved, q, sort, page, page_size))


@app.get("/api/torrents/ids")
def get_torrent_ids(danger: str | None = None, domain: list[str] = Query(default=[]),
                    source: str | None = None, status: str | None = None, unsaved: bool = False,
                    q: str | None = None, sort: str = "default") -> dict:
    with closing(db.connect()) as conn:
        ids = queries.torrent_ids(conn, _query(danger, domain, source, status, unsaved, q, sort, 1, 1))
    return {"count": len(ids), "ids": ids}


@app.get("/api/export")
def export_filtered(danger: str | None = None, domain: list[str] = Query(default=[]),
                    source: str | None = None, status: str | None = None, unsaved: bool = False,
                    q: str | None = None, sort: str = "default") -> StreamingResponse:
    with closing(db.connect()) as conn:
        data = queries.export_torrents(conn, _query(danger, domain, source, status, unsaved, q, sort, 1, 1))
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
