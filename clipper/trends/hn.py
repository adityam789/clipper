"""Hacker News front page via the Firebase API (no key)."""

from __future__ import annotations

from datetime import datetime, timezone

import httpx

from clipper.trends import SourceError, TrendItem

BASE = "https://hacker-news.firebaseio.com/v0"


def gravity(points: float, age_hours: float) -> float:
    """HN-style decay: fresh stories with the same points rank higher."""
    return points / (max(age_hours, 0.0) + 2.0) ** 1.5


def fetch_hn(client: httpx.Client, now: datetime, max_age_hours: float, limit: int = 40) -> list[TrendItem]:
    try:
        ids = client.get(f"{BASE}/topstories.json").raise_for_status().json()[:limit]
        items = [client.get(f"{BASE}/item/{i}.json").raise_for_status().json() for i in ids]
    except httpx.HTTPError as exc:
        raise SourceError(f"hn: {exc}") from exc
    out = []
    for it in items:
        if not it or it.get("type") != "story" or it.get("dead") or it.get("deleted") or not it.get("title"):
            continue
        posted = datetime.fromtimestamp(it["time"], tz=timezone.utc)
        age = (now - posted).total_seconds() / 3600
        if age > max_age_hours:
            continue
        points = it.get("score", 0)
        out.append(TrendItem(
            source="hn", title=it["title"], url=it.get("url") or f"https://news.ycombinator.com/item?id={it['id']}",
            published=posted, velocity=gravity(points, age),
            detail=f"{points} points, {it.get('descendants', 0)} comments",
        ))
    return out
