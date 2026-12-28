"""The local review page (`clipper review`). Listens on 127.0.0.1 only. The one thing that leaves the machine is
an upload, and only when a person clicks Upload on a clip they approved (publish_clip re-checks guard 6)."""

from __future__ import annotations

import threading
from urllib.parse import urlparse

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy.engine import Engine

from clipper.config import Config
from clipper.publish import PRIVACY, PublishError, current_visibility, publish_clip, set_visibility, video_stats
from clipper.publish import youtube
from clipper.review import service
from clipper.review.page import PAGE


class StatusBody(BaseModel):
    status: str
    note: str | None = None


class PublishBody(BaseModel):
    privacy: str = "private"
    synthetic: bool = False
    dry_run: bool = True  # the safe default: show what would be sent
    confirm_public: bool = False  # a public upload needs this on top of the click


class VisibilityBody(BaseModel):
    privacy: str
    confirm_public: bool = False


def create_app(cfg: Config, engine: Engine, *, synth=None, http_client: httpx.Client | None = None) -> FastAPI:
    upload_lock = threading.Lock()  # two clicks must not upload the same clip twice
    app = FastAPI(title="Clipper review", docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        # Another website must not be able to approve or edit through the browser. Writes need JSON
        # (which cross-site forms cannot send) and, when the browser says where it came from, the same host.
        if request.method != "GET":
            origin = request.headers.get("origin")
            if origin and urlparse(origin).netloc != request.headers.get("host"):
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
            if not request.headers.get("content-type", "").startswith("application/json"):
                return JSONResponse({"detail": "send JSON"}, status_code=415)
        return await call_next(request)

    def guarded(fn, *args, **kw):
        try:
            return fn(*args, **kw)
        except service.ReviewError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/", response_class=HTMLResponse)
    def index() -> str:
        return PAGE

    @app.get("/api/clips")
    def clips(status: str | None = None) -> dict:
        return {"counts": service.counts(engine), "clips": service.list_clips(engine, status)}

    @app.get("/api/clips/{clip_id}")
    def clip(clip_id: int) -> dict:
        return guarded(service.clip_view, cfg, engine, clip_id).model_dump(mode="json")

    @app.get("/media/{clip_id}.mp4")
    def media(clip_id: int) -> FileResponse:
        return FileResponse(guarded(service.media_path, engine, clip_id), media_type="video/mp4")

    @app.post("/api/clips/{clip_id}/status")
    def status(clip_id: int, body: StatusBody) -> dict:
        guarded(service.set_status, engine, clip_id, body.status, body.note)
        return {"ok": True}

    @app.post("/api/clips/{clip_id}/edit")
    def edit(clip_id: int, body: service.Edits) -> dict:
        try:
            new_id = service.edit_and_rerender(cfg, engine, clip_id, body, synth=synth)
        except service.ReviewError as exc:
            raise HTTPException(400, str(exc)) from exc
        except Exception as exc:  # ffmpeg, TTS or a missing asset: say so instead of a bare 500
            raise HTTPException(500, f"re-render failed ({exc.__class__.__name__}): {exc}") from exc
        return {"clip_id": new_id}

    @app.post("/api/clips/{clip_id}/publish")
    def publish(clip_id: int, body: PublishBody) -> dict:
        if body.privacy not in PRIVACY:
            raise HTTPException(400, f"privacy must be one of {', '.join(PRIVACY)}")
        if not body.dry_run and body.privacy == "public" and not body.confirm_public:
            raise HTTPException(400, "a public upload needs confirm_public")
        try:
            with upload_lock:
                done = publish_clip(cfg, engine, clip_id, client=http_client, privacy=body.privacy,
                                    synthetic=body.synthetic, dry_run=body.dry_run)
        except PublishError as exc:
            raise HTTPException(400, str(exc)) from exc
        except httpx.HTTPError as exc:  # network trouble: say which kind, never echo request details
            raise HTTPException(502, f"could not reach YouTube ({exc.__class__.__name__})") from exc
        return done.model_dump(mode="json")

    @app.get("/api/uploads/summary")
    def uploads_summary() -> dict:
        return service.uploads_summary(cfg, engine)

    @app.get("/api/clips/{clip_id}/stats")
    def stats(clip_id: int) -> dict:
        out = {"stats": None, "error": None}
        try:
            out["stats"] = video_stats(cfg, engine, clip_id, client=http_client)
        except PublishError as exc:
            out["error"] = str(exc)
        except httpx.HTTPError as exc:
            out["error"] = f"could not reach YouTube ({exc.__class__.__name__})"
        return out

    @app.get("/api/clips/{clip_id}/visibility")
    def visibility(clip_id: int) -> dict:
        out = {"can_manage": youtube.can_manage(cfg), "privacy": None, "error": None}
        try:
            out["privacy"] = current_visibility(cfg, engine, clip_id, client=http_client)
        except PublishError as exc:
            out["error"] = str(exc)
        except httpx.HTTPError as exc:
            out["error"] = f"could not reach YouTube ({exc.__class__.__name__})"
        return out

    @app.post("/api/clips/{clip_id}/visibility")
    def change_visibility(clip_id: int, body: VisibilityBody) -> dict:
        if body.privacy == "public" and not body.confirm_public:
            raise HTTPException(400, "making a video public needs confirm_public")
        try:
            with upload_lock:
                set_visibility(cfg, engine, clip_id, body.privacy, client=http_client)
        except PublishError as exc:
            raise HTTPException(400, str(exc)) from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"could not reach YouTube ({exc.__class__.__name__})") from exc
        return {"privacy": body.privacy}

    return app
