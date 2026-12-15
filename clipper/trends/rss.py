"""RSS and Atom feeds via feedparser. Feeds carry no engagement, so velocity is recency."""

from __future__ import annotations

import calendar
from datetime import datetime, timezone

import feedparser
import httpx

from clipper.trends import SourceError, TrendItem


def fetch_rss(
    client: httpx.Client, feed_url: str, now: datetime, max_age_hours: float, niche: str | None = None, limit: int = 25
) -> list[TrendItem]:
    try:
        resp = client.get(feed_url)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise SourceError(f"rss {feed_url}: {exc}") from exc
    feed = feedparser.parse(resp.content)
    if not feed.entries and (feed.bozo or not feed.feed.get("title")):
        raise SourceError(f"rss {feed_url}: not a readable feed")
    out = []
    for entry in feed.entries[:limit]:
        stamp = entry.get("published_parsed") or entry.get("updated_parsed")
        if not stamp or not entry.get("title") or not entry.get("link"):
            continue
        posted = datetime.fromtimestamp(calendar.timegm(stamp), tz=timezone.utc)
        age = (now - posted).total_seconds() / 3600
        if not 0 <= age <= max_age_hours:
            continue
        out.append(TrendItem(
            source="rss", title=entry["title"].strip(), url=entry["link"], published=posted,
            velocity=1.0 / (age + 2.0), niche_hint=niche, detail=f"{age:.0f}h old, {feed.feed.get('title', feed_url)}",
        ))
    return out
