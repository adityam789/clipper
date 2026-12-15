"""Originality guards that need shared state or rules.

- Guard 4, `pick_style`: rotate caption styles (and their voices) so clips are not one template.
- Guard 5, `recent_scripts` and `check_daily_cap`: history for the similarity check, and a cap on clips per day.
- Guard 7, `find_sensitive`: skip tragedies, health, finance and legal topics.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from typing import NamedTuple

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from clipper.config import Config
from clipper.models import Clip, ClipPlan, utcnow


class DailyCapReached(RuntimeError):
    """Guard 5: too many clips in the last 24 hours."""


class SensitiveHit(NamedTuple):
    category: str
    phrase: str


# --- guard 7: sensitive topics ---------------------------------------------------------------

@lru_cache(maxsize=256)
def _pattern(phrase: str) -> re.Pattern[str]:
    # whole words, with up to 3 trailing letters so "invest" matches "invested" and "investor"
    # but not "investigation"; spaces in a phrase match any run of whitespace
    body = r"\s+".join(re.escape(part) for part in phrase.split())
    return re.compile(rf"(?<!\w){body}\w{{0,3}}(?!\w)", re.IGNORECASE)


def match_phrase(text: str, phrases: list[str]) -> str | None:
    return next((p for p in phrases if _pattern(p).search(text)), None)


def find_sensitive(text: str, cfg: Config) -> SensitiveHit | None:
    """The first blocklist phrase found in `text` (whole words), with its category."""
    for category, phrases in cfg.blocklist_categories.items():
        phrase = match_phrase(text, phrases)
        if phrase:
            return SensitiveHit(category, phrase)
    return None


def sensitive_message(hit: SensitiveHit) -> str:
    return f"matched {hit.category} keyword '{hit.phrase}' (guard 7). Pass --allow-sensitive to override."


# --- guard 4: style rotation -----------------------------------------------------------------

def pick_style(cfg: Config, engine: Engine) -> str:
    """The style used least recently (never used first), ties broken by order in styles.yaml."""
    ids = [s.id for s in cfg.styles]
    if not cfg.settings.guards.rotate_styles or len(ids) == 1:
        return ids[0]
    with Session(engine) as s:
        used = [sid or ids[0] for sid in s.exec(select(ClipPlan.style_id).order_by(ClipPlan.id.desc()).limit(200)).all()]
    # a plan with no style was rendered with the first one
    age = {sid: used.index(sid) if sid in used else len(used) + 1 for sid in ids}  # 0 = most recent
    return max(ids, key=lambda sid: (age[sid], -ids.index(sid)))


# --- guard 5: similarity history and daily cap -----------------------------------------------

def recent_scripts(cfg: Config, engine: Engine) -> list[str]:
    """Voiceovers of the latest clips that were not rejected, newest first."""
    n = cfg.settings.guards.similarity_window
    with Session(engine) as s:
        kept = select(Clip.plan_id).where(Clip.review_status != "rejected")
        plans = s.exec(select(ClipPlan).where(ClipPlan.id.in_(kept)).order_by(ClipPlan.id.desc()).limit(n)).all()
        return [p.voiceover for p in plans]


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def clips_last_24h(engine: Engine) -> int:
    cutoff = utcnow() - timedelta(hours=24)
    with Session(engine) as s:
        rows = s.exec(select(Clip.created_at).where(Clip.review_status != "rejected").order_by(Clip.id.desc()).limit(500)).all()
    return sum(1 for r in rows if _aware(r) >= cutoff)


def check_daily_cap(cfg: Config, engine: Engine) -> None:
    cap = cfg.settings.guards.daily_cap
    made = clips_last_24h(engine)
    if cap > 0 and made >= cap:
        raise DailyCapReached(
            f"{made} clips in the last 24 hours (cap {cap}, guards.daily_cap in config/settings.yaml). "
            "Review or reject some, wait, or pass --ignore-cap."
        )
