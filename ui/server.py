"""FastAPI routes for the desktop UI.

Bound to 127.0.0.1 only.  The lightbox has to serve originals from anywhere on
disk, which is an arbitrary-file-read hole if done carelessly, so every served
path is resolved and checked against the configured roots, and the API requires
a token minted at startup.
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import queue
import secrets
import shutil
import sys
import threading

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               Response, StreamingResponse)
from fastapi.staticfiles import StaticFiles

from photo_consolidate import lp
from ui import config, thumbs
from ui.jobs import WRITES, JobManager, classify_plan
from ui.library import (COUNT_TTL, FOLDER_TTL, VIEW_GROUPS, VIEWS, Library,
                        path_from_ref)

STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")

TOKEN = secrets.token_urlsafe(24)
jobs = JobManager()
_state_lock = threading.Lock()
_cfg = config.load()
_lib = Library(_cfg)


def current_config() -> dict:
    with _state_lock:
        return dict(_cfg)


def _reload_library(cfg: dict):
    global _lib
    with _state_lock:
        _lib.close()
        _lib = Library(cfg)


def library() -> Library:
    with _state_lock:
        return _lib


def require_token(request: Request):
    """Anything under /api needs the startup token.

    Without it any other process on the machine could drive the app -- start an
    apply, or read files through /file -- just by knowing the port.
    """
    sent = (request.headers.get("x-token")
            or request.query_params.get("token", ""))
    if not secrets.compare_digest(sent, TOKEN):
        raise HTTPException(status_code=403, detail="bad or missing token")


def safe_path(path: str) -> str:
    """Resolve `path` and confirm it lies under a configured root.

    realpath first, so a symlink pointing out of the tree is rejected on where
    it actually lands rather than on how it is spelled.
    """
    if not path:
        raise HTTPException(status_code=400, detail="no path")
    roots = config.roots(current_config())
    if not roots:
        raise HTTPException(status_code=403, detail="no directories configured")
    try:
        real = os.path.realpath(path)
    except OSError:
        raise HTTPException(status_code=400, detail="unresolvable path")
    for root in roots:
        if real == root or real.startswith(root + os.sep):
            return real
    raise HTTPException(status_code=403, detail="path is outside the configured "
                                                "directories")


def _resolve(ref: str, path: str) -> str:
    """Prefer the byte-safe ref; fall back to a plain path."""
    if ref:
        try:
            return path_from_ref(ref)
        except Exception:
            raise HTTPException(status_code=400, detail="bad file reference")
    return path


def create_app() -> FastAPI:
    app = FastAPI(title="photo-consolidate", docs_url=None, redoc_url=None)

    # ---- shell ----------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def index():
        with open(os.path.join(STATIC, "index.html"), encoding="utf-8") as fh:
            html = fh.read()
        # The script and stylesheet are addressed by their modification time.
        # Their URLs are otherwise the same on every launch, and they are
        # served with no Cache-Control, so a browser is free to reuse the copy
        # it has -- and the native window's embedded one (WebView2 on Windows)
        # keeps its cache between launches and does exactly that.  The window
        # then runs last month's script against this month's server: whatever
        # was added since simply is not there, with nothing logged.
        for name in ("app.js", "style.css"):
            try:
                stamp = os.stat(os.path.join(STATIC, name)).st_mtime_ns
            except OSError:
                continue
            html = html.replace(f'"/static/{name}"',
                                f'"/static/{name}?v={stamp}"')
        # The token is injected rather than fetched, so it never needs an
        # unauthenticated endpoint that hands it out.
        return HTMLResponse(html.replace("__TOKEN__", TOKEN),
                            headers={"Cache-Control": "no-store"})

    # Browsers ask for /favicon.ico on their own, before any markup is read,
    # and an unauthenticated 404 for it is what puts a blank page icon in the
    # tab.  Served without the token: it is the same bytes shipped in /static.
    @app.get("/favicon.ico", include_in_schema=False)
    def favicon():
        return FileResponse(os.path.join(STATIC, "favicon.ico"),
                            media_type="image/x-icon")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    # ---- config ---------------------------------------------------------
    @app.get("/api/config", dependencies=[Depends(require_token)])
    def get_config():
        cfg = current_config()
        return {"config": cfg, "errors": config.validate(cfg),
                "free": _free_space(cfg), "platform": sys.platform,
                "config_path": config.config_path()}

    @app.post("/api/config", dependencies=[Depends(require_token)])
    async def set_config(request: Request):
        global _cfg
        incoming = await request.json()
        errors = config.validate({**current_config(), **incoming})
        saved = config.save({**current_config(), **incoming})
        with _state_lock:
            _cfg = saved
        _reload_library(saved)
        return {"config": saved, "errors": errors, "free": _free_space(saved)}

    def _free_space(cfg):
        out = {}
        for key in ("output_dir", "nonphoto_dir", "review_dir"):
            d = cfg.get(key)
            if d and os.path.isdir(d):
                try:
                    u = shutil.disk_usage(lp(d))
                    out[key] = {"free": u.free, "total": u.total}
                except OSError:
                    pass
        return out

    # ---- library --------------------------------------------------------
    @app.get("/api/views", dependencies=[Depends(require_token)])
    def views():
        lib = library()
        # While a job is writing, the counts are the thing the user is watching
        # move.  Holding them for the usual five seconds makes the sidebar look
        # stuck, so it is refreshed nearly every ask for as long as one runs.
        cur = jobs.current
        counts = lib.counts(max_age=0.5 if (cur and cur.running) else COUNT_TTL)

        def view(k):
            return {"key": k, "label": VIEWS[k][0], "count": counts.get(k, 0)}

        return {"groups": [{"title": title,
                            "views": [view(k) for k in keys if k in VIEWS]}
                           for title, keys in VIEW_GROUPS],
                # Flat list as well: the grouping is a presentation choice, and
                # nothing that only wants the counts should have to unpick it.
                "views": [view(k) for k in VIEWS],
                "ready": lib.manifest is not None}

    @app.get("/api/files", dependencies=[Depends(require_token)])
    def files(view: str = "library", limit: int = Query(200, ge=1, le=1000),
              cursor: str | None = None, sort: str = "date",
              desc: bool = False, kind: str | None = None,
              q: str | None = None, folder: str | None = None,
              group: str = "folder"):
        return library().page(view=view, limit=limit, cursor=cursor, sort=sort,
                              desc=desc, kind=kind, q=q, folder=folder,
                              group=group)

    @app.get("/api/folders", dependencies=[Depends(require_token)])
    def folders(view: str = "library", kind: str | None = None,
                q: str | None = None, group: str = "folder"):
        """Every directory (or, grouped by date, month) for the gallery's tree.

        Deliberately unpaged: the tree is only useful whole, and the query is
        capped server-side rather than made scrollable.
        """
        cur = jobs.current
        return library().folders(view=view, kind=kind, q=q, group=group,
                                 max_age=1.0 if (cur and cur.running)
                                 else FOLDER_TTL)

    @app.get("/api/file/{file_id}", dependencies=[Depends(require_token)])
    def file_detail(file_id: int):
        d = library().detail(file_id)
        if d is None:
            raise HTTPException(status_code=404, detail="no such file")
        return d

    @app.get("/api/thumb")
    def thumb(ref: str = "", path: str = "",
              size: int = Query(256, ge=32, le=1024), token: str = ""):
        if not secrets.compare_digest(token, TOKEN):
            raise HTTPException(status_code=403, detail="bad token")
        real = safe_path(_resolve(ref, path))
        data = thumbs.render(real, size)
        if data is None:
            # 204 rather than 404: the file is known, it just has no preview,
            # and the grid should draw a placeholder without logging an error.
            return Response(status_code=204)
        return Response(data, media_type="image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})

    @app.get("/api/original")
    def original(ref: str = "", path: str = "", token: str = ""):
        if not secrets.compare_digest(token, TOKEN):
            raise HTTPException(status_code=403, detail="bad token")
        real = safe_path(_resolve(ref, path))
        if not os.path.isfile(lp(real)):
            raise HTTPException(status_code=404, detail="not on disk")
        mt = mimetypes.guess_type(real)[0] or "application/octet-stream"
        return FileResponse(real, media_type=mt)

    # ---- jobs -----------------------------------------------------------
    # ---- devices (import) ----------------------------------------------
    # Phones are reached through Windows Portable Devices.  Both calls are
    # read-only; a device that is locked, unplugged or not trusted comes back
    # as {"error": ...} with what to do, rather than as a failure.
    @app.get("/api/devices", dependencies=[Depends(require_token)])
    def devices():
        import device_wpd
        try:
            return {"devices": device_wpd.list_devices()}
        except device_wpd.DeviceUnavailable as e:
            return {"devices": [], "error": str(e)}
        except Exception as e:
            return {"devices": [], "error": f"{type(e).__name__}: {e}"}

    @app.get("/api/devices/folders", dependencies=[Depends(require_token)])
    def device_folders(id: str = "", path: str = "", name: str = ""):
        import device_wpd
        try:
            return {"folders": device_wpd.list_folders(id, path, name)}
        except device_wpd.DeviceUnavailable as e:
            return {"folders": [], "error": str(e)}
        except Exception as e:
            return {"folders": [], "error": f"{type(e).__name__}: {e}"}

    @app.post("/api/job/{action}", dependencies=[Depends(require_token)])
    async def start_job(action: str, request: Request):
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        apply = bool(body.get("apply"))
        # "Start fresh" in the UI: throw away the plan the last dry run left and
        # score everything again.
        rescan = bool(body.get("rescan"))
        # Carry out the decisions already on file and classify nothing new --
        # what the Apply button sends, so half a plan can be acted on.
        apply_only = bool(body.get("apply_only"))
        cfg = current_config()

        if apply and action not in WRITES:
            raise HTTPException(status_code=400,
                                detail=f"'{action}' does not write anything")
        if apply_only and action != "classify":
            # `consolidate apply` is already apply-only by construction, so the
            # flag would be a second way to say the same thing for that half.
            raise HTTPException(status_code=400,
                                detail=f"'{action}' has no apply-only mode")
        if action == "classify" and apply and not (cfg.get("nonphoto_dir")
                                                   or cfg.get("review_dir")):
            raise HTTPException(status_code=400,
                                detail="set a non-photo or review directory first")
        # Only what this action uses: an audit or a split never reads the
        # source, so a missing source drive is no reason to refuse one.
        errors = config.validate(cfg, action)
        if errors:
            raise HTTPException(status_code=400, detail="; ".join(errors))
        try:
            job = jobs.start(action, cfg, apply, rescan, apply_only)
        except (RuntimeError, ValueError) as e:
            raise HTTPException(status_code=409, detail=str(e))
        return job.status()

    @app.get("/api/plan/classify", dependencies=[Depends(require_token)])
    def classify_plan_status():
        """The plan a previous dry run left behind, so the UI can offer to
        continue it instead of paying for the same pass twice."""
        return classify_plan(current_config())

    @app.get("/api/pending/summary", dependencies=[Depends(require_token)])
    def pending_summary():
        """What an apply would do right now, and how much is held back."""
        return library().pending_summary()

    @app.post("/api/exclude", dependencies=[Depends(require_token)])
    async def set_excluded(request: Request):
        """Hold back, or release, a batch of pending files by handle."""
        try:
            body = await request.json()
        except Exception:
            body = {}
        refs = body.get("refs")
        if not isinstance(refs, list) or not refs:
            raise HTTPException(status_code=400, detail="no files given")
        if len(refs) > 20000:
            raise HTTPException(status_code=400, detail="too many files at once")
        if not all(isinstance(r, str) for r in refs):
            raise HTTPException(status_code=400, detail="bad file handle")
        cur = jobs.current
        # The CLIs own these rows while they run.  Refusing outright beats
        # waiting on a lock the user cannot see and would not understand.
        if cur is not None and cur.running and cur.action in WRITES:
            raise HTTPException(
                status_code=409,
                detail=f"'{cur.action}' is running - wait for it to finish")
        return library().set_excluded(refs, bool(body.get("excluded", True)))

    @app.get("/api/job", dependencies=[Depends(require_token)])
    def job_status():
        cur = jobs.current
        return {"current": cur.status() if cur else None,
                "history": [j.status() for j in reversed(jobs.history[-10:])]}

    @app.post("/api/job/{job_id}/cancel", dependencies=[Depends(require_token)])
    def cancel(job_id: str):
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        job.cancel()
        return job.status()

    @app.get("/api/job/{job_id}/events")
    async def events(job_id: str, token: str = ""):
        if not secrets.compare_digest(token, TOKEN):
            raise HTTPException(status_code=403, detail="bad token")
        job = jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail="no such job")
        q = job.subscribe()

        async def stream():
            loop = asyncio.get_running_loop()
            try:
                while True:
                    try:
                        ev = await loop.run_in_executor(None, q.get, True, 15)
                    except queue.Empty:
                        yield ": keepalive\n\n"      # keeps proxies/WebView happy
                        continue
                    yield f"data: {json.dumps(ev)}\n\n"
                    if ev.get("t") == "end":
                        break
            finally:
                job.unsubscribe(q)

        return StreamingResponse(stream(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache",
                                          "X-Accel-Buffering": "no"})

    # ---- maintenance ----------------------------------------------------
    @app.post("/api/thumbs/clear", dependencies=[Depends(require_token)])
    def clear_thumbs():
        return {"removed": thumbs.clear()}

    @app.get("/api/reveal", dependencies=[Depends(require_token)])
    def reveal(ref: str = "", path: str = ""):
        """Open the containing folder in Explorer / Finder."""
        real = safe_path(_resolve(ref, path))
        try:
            if sys.platform == "win32":
                os.startfile(os.path.dirname(real))        # noqa: S606
            elif sys.platform == "darwin":
                import subprocess
                subprocess.Popen(["open", "-R", real])
            else:
                import subprocess
                subprocess.Popen(["xdg-open", os.path.dirname(real)])
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))
        return {"ok": True}

    @app.exception_handler(Exception)
    async def unhandled(request: Request, exc: Exception):
        return JSONResponse(status_code=500, content={"detail": str(exc)})

    return app
