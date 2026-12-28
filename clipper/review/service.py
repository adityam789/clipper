"""Guard 6: a human approves every clip. The logic behind `clipper review`, with no web code in it.

Reviewing means watching the clip, reading what it says and where its footage came from,
then approving, rejecting, or editing the text and rendering again. Edits are checked
against the same rules as written plans (word budget, one sentence per shot, sensitive topics).
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from pydantic import BaseModel
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from clipper import guards
from clipper.config import Config
from clipper.edit.montage import sentences
from clipper.gather.license import credit_line, license_warning
from clipper.models import Asset, Clip, ClipPlan, Topic, Upload
from clipper.write.montage import narration_budget
from clipper.write.planner import word_budget
from clipper.write.similarity import similarity

STATUSES = ("pending", "approved", "rejected")


class ReviewError(ValueError):
    """A request the reviewer can fix: unknown clip, bad edit, unsupported status."""


class Credit(BaseModel):
    asset_id: int
    kind: str
    license: str
    credit: str
    seconds: float
    warning: str | None = None


class ClipView(BaseModel):
    id: int
    plan_id: int
    status: str
    note: str | None
    created_at: datetime
    duration: float
    file_exists: bool
    mode: str
    topic: str | None
    hook: str
    script: str
    title: str
    description: str
    hashtags: list[str]
    cards: list[str]
    style_id: str | None
    credits: list[Credit]
    flags: list[str]
    uploaded: str | None = None  # link, once the clip is on YouTube
    publish_privacy: str = "private"  # the defaults the page offers when uploading
    publish_synthetic: bool = False


def _words(text: str) -> int:
    return len(re.findall(r"[a-z0-9']+", text.lower()))


def _uploaded_ids(s: Session) -> set[int]:
    return set(s.exec(select(Upload.clip_id).where(Upload.platform == "youtube")).all())


def counts(engine: Engine) -> dict[str, int]:
    with Session(engine) as s:
        rows = s.exec(select(Clip.id, Clip.review_status)).all()
        done = _uploaded_ids(s)
    out = {st: sum(1 for i, x in rows if x == st and i not in done) for st in STATUSES}
    out["uploaded"] = sum(1 for i, _ in rows if i in done)
    return out


def list_clips(engine: Engine, status: str | None = None) -> list[dict]:
    """Short rows for the queue, newest first."""
    with Session(engine) as s:
        q = select(Clip, ClipPlan).join(ClipPlan, ClipPlan.id == Clip.plan_id).order_by(Clip.id.desc())
        done = {u.clip_id: u for u in s.exec(select(Upload).where(Upload.platform == "youtube")).all()}
        rows = s.exec(q).all()
        if status == "uploaded":
            rows = sorted((r for r in rows if r[0].id in done), key=lambda r: done[r[0].id].posted_at or r[0].created_at, reverse=True)
        elif status:
            rows = [r for r in rows if r[0].review_status == status and r[0].id not in done]
        return [
            {"id": c.id, "status": "uploaded" if c.id in done else c.review_status, "title": p.title,
             "duration": round(c.duration, 1), "mode": p.mode, "created_at": c.created_at.isoformat(),
             "uploaded_at": done[c.id].posted_at.isoformat() if c.id in done and done[c.id].posted_at else None}
            for c, p in rows
        ]


def uploads_summary(cfg: Config, engine: Engine, *, today: date | None = None) -> dict:
    """Numbers for the Uploaded tab, all from our own database (no network)."""
    today = today or datetime.now().astimezone().date()  # local days, to match the times the page shows
    limit = cfg.settings.publish.youtube.max_uploads_per_day
    with Session(engine) as s:
        ups = s.exec(select(Upload).where(Upload.platform == "youtube")).all()
        modes: Counter = Counter()
        styles: Counter = Counter()
        footage: Counter = Counter()
        seconds = 0.0
        for up in ups:
            clip = s.get(Clip, up.clip_id)
            plan = s.get(ClipPlan, clip.plan_id) if clip else None
            if clip is None or plan is None:
                continue
            seconds += clip.duration
            modes[plan.mode] += 1
            styles[plan.style_id or "default"] += 1
            for seg in plan.parsed_segments():
                asset = s.get(Asset, seg.asset_id)
                if asset is not None:
                    footage[asset.license] += seg.duration
    aware = lambda d: d if d.tzinfo else d.replace(tzinfo=timezone.utc)  # noqa: E731
    stamps = [aware(u.posted_at) for u in ups if u.posted_at]
    days = [today - timedelta(days=i) for i in range(13, -1, -1)]
    last24 = sum(1 for t in stamps if t >= datetime.now(timezone.utc) - timedelta(hours=24))
    return {
        "total": len(ups), "last_24h": last24, "daily_limit": limit,
        "quota_used_estimate": last24 * 1600, "quota_daily": 10000,  # an upload costs about 1,600 units
        "avg_duration": round(seconds / len(ups), 1) if ups else 0, "total_seconds": round(seconds),
        "per_day": [{"day": d.isoformat(), "count": sum(1 for t in stamps if t.astimezone().date() == d)} for d in days],
        "by_mode": dict(modes), "by_style": dict(styles),
        "footage_seconds_by_license": {k: round(v, 1) for k, v in footage.most_common()},
        "first_upload": min(stamps).isoformat() if stamps else None, "last_upload": max(stamps).isoformat() if stamps else None,
    }


def clip_view(cfg: Config, engine: Engine, clip_id: int) -> ClipView:
    with Session(engine) as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise ReviewError(f"no clip with id {clip_id}")
        plan = s.get(ClipPlan, clip.plan_id)
        topic = s.get(Topic, plan.topic_id) if plan.topic_id else None
        credits = []
        for seg in plan.parsed_segments():
            asset = s.get(Asset, seg.asset_id)
            if asset is None:
                continue
            credits.append(Credit(
                asset_id=asset.id, kind=asset.kind, license=asset.license, seconds=round(seg.duration, 1),
                credit=credit_line(asset.license, asset.creator, asset.title), warning=license_warning(asset.license),
            ))
        others = [
            p.voiceover for p in s.exec(
                select(ClipPlan).where(ClipPlan.id != plan.id, ClipPlan.id.in_(
                    select(Clip.plan_id).where(Clip.review_status != "rejected"))).order_by(ClipPlan.id.desc())
                .limit(cfg.settings.guards.similarity_window)
            ).all()
        ]
        up = s.exec(select(Upload).where(Upload.clip_id == clip.id, Upload.platform == "youtube")).first()
        view = ClipView(
            id=clip.id, plan_id=plan.id, status=clip.review_status, note=clip.reviewer_note, created_at=clip.created_at,
            duration=round(clip.duration, 1), file_exists=Path(clip.path).exists(), mode=plan.mode,
            topic=topic.title if topic else None, hook=plan.hook, script=plan.script, title=plan.title,
            description=plan.description, hashtags=list(plan.hashtags), cards=list(plan.on_screen_text),
            style_id=plan.style_id, credits=credits, flags=[],
            uploaded=f"https://www.youtube.com/shorts/{up.platform_id}" if up and up.platform_id else None,
            publish_privacy=cfg.settings.publish.youtube.privacy, publish_synthetic=cfg.settings.publish.youtube.synthetic_media,
        )
    view.flags = _flags(cfg, view, others)
    return view


def _flags(cfg: Config, v: ClipView, others: list[str]) -> list[str]:
    flags = []
    if not v.file_exists:
        flags.append("the video file is missing from disk")
    if (hit := guards.find_sensitive(f"{v.title} {v.hook} {v.script}", cfg)):
        flags.append(f"touches a sensitive {hit.category} topic ('{hit.phrase}'): check it before approving")
    voiceover = f"{v.hook} {v.script}"
    best = max(((similarity(voiceover, o), o) for o in others), default=(0.0, ""))
    if best[0] >= cfg.settings.guards.similarity_threshold:
        flags.append(f"{best[0]:.0%} similar to an earlier clip: \"{best[1][:70]}\"")
    for c in v.credits:
        if c.warning:
            flags.append(f"asset {c.asset_id}: {c.warning}")
    if any(c.kind == "video" for c in v.credits):
        flags.append("the footage is third-party: check the creator's original upload before monetizing")
    return flags


def media_path(engine: Engine, clip_id: int) -> Path:
    with Session(engine) as s:
        clip = s.get(Clip, clip_id)
    if clip is None or not Path(clip.path).exists():
        raise ReviewError(f"no video file for clip {clip_id}")
    return Path(clip.path)


def set_status(engine: Engine, clip_id: int, status: str, note: str | None = None) -> None:
    if status not in STATUSES:
        raise ReviewError(f"status must be one of {', '.join(STATUSES)}")
    with Session(engine) as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise ReviewError(f"no clip with id {clip_id}")
        if status == "approved" and not Path(clip.path).exists():
            raise ReviewError("the video file is missing, so this clip cannot be approved")
        clip.review_status = status
        clip.reviewer_note = (note or "").strip() or None
        s.add(clip)
        s.commit()


# --- editing ----------------------------------------------------------------------------------

class Edits(BaseModel):
    hook: str | None = None
    script: str | None = None
    title: str | None = None
    description: str | None = None
    hashtags: list[str] | None = None
    cards: list[str] | None = None


def validate_edits(cfg: Config, plan: ClipPlan, edits: Edits) -> dict:
    """The plan fields after the edit, or a ReviewError that says what to fix."""
    hook = (edits.hook if edits.hook is not None else plan.hook).strip()
    script = (edits.script if edits.script is not None else plan.script).strip()
    title = (edits.title if edits.title is not None else plan.title).strip()
    description = (edits.description if edits.description is not None else plan.description).strip()
    tags = edits.hashtags if edits.hashtags is not None else plan.hashtags
    cards = [c.strip() for c in (edits.cards if edits.cards is not None else plan.on_screen_text)]
    hashtags = [t for t in ("#" + re.sub(r"\W+", "", x.lstrip("#")) for x in tags) if len(t) > 1]

    problems = []
    if len(hook) < 3 or (plan.mode == "single" and len(script) < 3):
        problems.append("the hook and the script cannot be empty")
    if not 3 <= len(title) <= 70:
        problems.append("the title must be 3 to 70 characters")
    if len(description) > 400:
        problems.append("the description is over 400 characters")
    limit = cfg.settings.montage.card_chars
    problems += [f"card {i} is over {limit} characters" for i, c in enumerate(cards, 1) if len(c) > limit]
    n_segments = len(plan.segments)
    n_words = _words(f"{hook} {script}")
    if plan.mode == "single":
        hi = word_budget(plan.parsed_segments()[0].duration, cfg)[1]
    else:
        hi = narration_budget(cfg)[1]
        beats = len(sentences(f"{hook} {script}"))
        if beats != n_segments:
            problems.append(
                f"this clip has {n_segments} shots, one per sentence, so the hook plus script must be exactly "
                f"{n_segments} sentences (it has {beats})"
            )
        if len(cards) > n_segments:
            problems.append(f"only {n_segments} cards fit (one per shot); there are {len(cards)}")
    if n_words > hi:
        problems.append(f"the voiceover is {n_words} words; at most {hi} fit this clip's length")
    if (hit := guards.find_sensitive(f"{title} {hook} {script}", cfg)):
        problems.append(f"{guards.sensitive_message(hit)} Edit the text, or write a different clip.")
    if problems:
        raise ReviewError("; ".join(problems))
    return {"hook": hook, "script": script, "title": title, "description": description, "hashtags": hashtags,
            "on_screen_text": cards}


def edit_and_rerender(cfg: Config, engine: Engine, clip_id: int, edits: Edits, *, synth=None) -> int:
    """Apply the edit to the clip's plan, render again, and retire the old clip. Returns the new clip id.

    The replacement does not count against the daily cap because it takes the old clip's place.
    """
    from clipper import pipeline

    with Session(engine) as s:
        clip = s.get(Clip, clip_id)
        if clip is None:
            raise ReviewError(f"no clip with id {clip_id}")
        plan = s.get(ClipPlan, clip.plan_id)
        new = validate_edits(cfg, plan, edits)
        before = {k: getattr(plan, k) for k in new}
        plan_id = plan.id
        for k, v in new.items():
            setattr(plan, k, v)
        s.add(plan)
        s.commit()
    try:
        replacement, _ = pipeline.render_plan(cfg, engine, plan_id, synth=synth, ignore_cap=True)
    except Exception:
        with Session(engine) as s:  # the render failed: put the old text back
            plan = s.get(ClipPlan, plan_id)
            for k, v in before.items():
                setattr(plan, k, v)
            s.add(plan)
            s.commit()
        raise
    with Session(engine) as s:
        for old in s.exec(select(Clip).where(Clip.plan_id == plan_id, Clip.id != replacement.id,
                                             Clip.review_status != "rejected")).all():
            old.review_status = "rejected"
            old.reviewer_note = f"replaced by clip {replacement.id} after an edit"
            s.add(old)
        s.commit()
    return replacement.id
