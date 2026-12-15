"""Stage 1, the trend radar: collectors, scoring and dedupe. See radar.py for the entry point."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

USER_AGENT = "clipper/0.1 (local trend reader)"  # honest and generic: no personal details


class TrendItem(BaseModel):
    """One story or video as a single source reports it."""

    source: str  # reddit | hn | rss | youtube | wikipedia
    title: str
    url: str
    published: datetime | None = None
    velocity: float = 0.0  # source-specific raw momentum, higher is hotter; scored per source
    niche_hint: str | None = None  # set when the feed itself belongs to a niche
    detail: str = ""  # e.g. "812 points, 240 comments"


class SourceError(RuntimeError):
    """A collector failed (blocked, rate limited, offline). The radar warns and carries on."""
