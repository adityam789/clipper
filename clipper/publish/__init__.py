"""Stage 9, the publisher. Guard 6 lives here: only a clip a human approved can be uploaded, and only once.

Checks, in order: the clip is approved, its file exists, it was not uploaded before, the daily upload
limit is not reached, and the finished text still passes the sensitive-topic filter. A dry run prints
exactly what would be sent and touches no network.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
from pydantic import BaseModel
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from clipper import guards
from clipper.config import Config
from clipper.gather.license import montage_credit
from clipper.models import Asset, Clip, ClipPlan, Upload, utcnow
from clipper.publish import youtube
from clipper.publish.youtube import PublishError

PRIVACY = ("private", "unlisted", "public")


class Published(BaseModel):
    clip_id: int
    video_id: str | None
    url: str | None
    metadata: dict
    dry_run: bool


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/shorts/{video_id}"


def uploads_last_24h(engine: Engine, platform: str = "youtube") -> int:
    cutoff = utcnow() - timedelta(hours=24)
    with Session(engine) as s:
        rows = s.exec(select(Upload.posted_at).where(Upload.platform == platform).order_by(Upload.id.desc()).limit(200)).all()
    aware = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    return sum(1 for r in rows if isinstance(r, datetime) and aware(r) >= cutoff)


def next_approved(engine: Engine) -> int | None:
    """The oldest approved clip that has not been uploaded to YouTube."""
    with Session(engine) as s:
        done = select(Upload.clip_id).where(Upload.platform == "youtube")
        clip = s.exec(select(Clip).where(Clip.review_status == "approved", Clip.id.not_in(done)).order_by(Clip.id)).first()
    return clip.id if clip else None


def _upload_of(engine: Engine, clip_id: int) -> Upload:
    with Session(engine) as s:
        up = s.exec(select(Upload).where(Upload.clip_id == clip_id, Upload.platform == "youtube")).first()
    if up is None or not up.platform_id:
        raise PublishError(f"clip {clip_id} is not on YouTube yet.")
    return up


def current_visibility(cfg: Config, engine: Engine, clip_id: int, *, client: httpx.Client | None = None) -> str:
    """What YouTube says the uploaded clip's visibility is right now."""
    up = _upload_of(engine, clip_id)
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        return youtube.get_privacy(youtube.access_token(cfg, client), up.platform_id, client)
    finally:
        if own:
            client.close()


def video_stats(cfg: Config, engine: Engine, clip_id: int, *, client: httpx.Client | None = None) -> dict:
    """Live view, like and comment counts for an uploaded clip (1 quota unit). Nothing is stored."""
    import os

    up = _upload_of(engine, clip_id)
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        token = youtube.access_token(cfg, client) if youtube.can_manage(cfg) else None
        return youtube.get_stats(up.platform_id, client, token=token, api_key=os.environ.get("YT_API_KEY", "").strip() or None)
    finally:
        if own:
            client.close()


def set_visibility(cfg: Config, engine: Engine, clip_id: int, privacy: str, *, client: httpx.Client | None = None) -> None:
    """Change an uploaded clip's visibility. Making it more visible needs the clip to still be approved (guard 6);
    making it private is always allowed."""
    if privacy not in PRIVACY:
        raise PublishError(f"privacy must be one of {', '.join(PRIVACY)}")
    up = _upload_of(engine, clip_id)
    if privacy != "private":
        clip, _, _ = _load(engine, clip_id)
        if clip.review_status != "approved":
            raise PublishError(f"clip {clip_id} is {clip.review_status}, not approved, so it cannot be made {privacy}.")
    if not youtube.can_manage(cfg):
        raise PublishError("this sign-in cannot edit videos. Run `clipper auth youtube --manage` to allow it.")
    own = client is None
    client = client or httpx.Client(timeout=30.0)
    try:
        youtube.set_privacy(youtube.access_token(cfg, client), up.platform_id, privacy, client)
    finally:
        if own:
            client.close()


def _load(engine: Engine, clip_id: int) -> tuple[Clip, ClipPlan, list[tuple[str, str | None, str | None]]]:
    with Session(engine) as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise PublishError(f"no clip with id {clip_id}")
        plan = s.get(ClipPlan, clip.plan_id)
        sources = []
        for seg in plan.parsed_segments():
            asset = s.get(Asset, seg.asset_id)
            if asset is not None:
                sources.append((asset.license, asset.creator, asset.title))
        return clip, plan, sources


def publish_clip(
    cfg: Config, engine: Engine, clip_id: int, *, client: httpx.Client | None = None,
    privacy: str | None = None, synthetic: bool | None = None, dry_run: bool = False,
) -> Published:
    settings = cfg.settings.publish.youtube
    privacy = privacy or settings.privacy
    if privacy not in PRIVACY:
        raise PublishError(f"privacy must be one of {', '.join(PRIVACY)}")
    clip, plan, sources = _load(engine, clip_id)

    if clip.review_status != "approved":  # guard 6
        raise PublishError(f"clip {clip_id} is {clip.review_status}, not approved. Watch it and approve it in `clipper review` first.")
    if not Path(clip.path).exists():
        raise PublishError(f"the video file for clip {clip_id} is missing: {clip.path}")
    with Session(engine) as s:
        earlier = s.exec(select(Upload).where(Upload.clip_id == clip_id, Upload.platform == "youtube")).first()
    if earlier is not None:
        raise PublishError(f"clip {clip_id} was already uploaded: {watch_url(earlier.platform_id or '?')}")
    if hit := guards.find_sensitive(f"{plan.title} {plan.hook} {plan.script}", cfg):  # guard 7, once more at the door
        raise PublishError(f"not uploading: the text {guards.sensitive_message(hit)}")
    made = uploads_last_24h(engine)
    if not dry_run and made >= settings.max_uploads_per_day:
        raise PublishError(
            f"{made} uploads in the last 24 hours (limit {settings.max_uploads_per_day}, publish.youtube.max_uploads_per_day). "
            "YouTube's free quota allows about 6 a day."
        )

    metadata = youtube.build_metadata(
        title=plan.title, description=plan.description, hashtags=list(plan.hashtags),
        credits=montage_credit(sources) if sources else "", category_id=settings.category_id, privacy=privacy,
        synthetic=settings.synthetic_media if synthetic is None else synthetic, made_for_kids=settings.made_for_kids,
    )
    if dry_run:
        return Published(clip_id=clip_id, video_id=None, url=None, metadata=metadata, dry_run=True)

    own = client is None
    client = client or httpx.Client(timeout=httpx.Timeout(300.0, connect=15.0))
    try:
        video_id = youtube.upload_video(youtube.access_token(cfg, client), Path(clip.path), metadata, client)
    finally:
        if own:
            client.close()
    with Session(engine) as s:
        s.add(Upload(clip_id=clip_id, platform="youtube", platform_id=video_id, posted_at=utcnow()))
        s.commit()
    return Published(clip_id=clip_id, video_id=video_id, url=watch_url(video_id), metadata=metadata, dry_run=False)
