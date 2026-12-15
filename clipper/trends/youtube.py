"""YouTube Data API v3 mostPopular chart (free quota: 10,000 units a day, this costs 1)."""

from __future__ import annotations

import os
from datetime import datetime

import httpx

from clipper.trends import SourceError, TrendItem

URL = "https://www.googleapis.com/youtube/v3/videos"


def fetch_youtube(client: httpx.Client, now: datetime, max_age_hours: float, region: str = "US", limit: int = 30) -> list[TrendItem]:
    key = os.environ.get("YT_API_KEY", "").strip()
    if not key:
        raise SourceError("youtube: YT_API_KEY not set (add it to .env to enable this source)")
    try:
        resp = client.get(URL, headers={"x-goog-api-key": key}, params={
            "part": "snippet,statistics", "chart": "mostPopular", "regionCode": region, "maxResults": limit,
        })
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise SourceError(f"youtube: {exc}") from exc
    out = []
    for v in resp.json().get("items", []):
        posted = datetime.fromisoformat(v["snippet"]["publishedAt"].replace("Z", "+00:00"))
        age = (now - posted).total_seconds() / 3600
        if not 0 <= age <= max_age_hours:
            continue
        views = int(v.get("statistics", {}).get("viewCount", 0))
        out.append(TrendItem(
            source="youtube", title=v["snippet"]["title"], url=f"https://www.youtube.com/watch?v={v['id']}",
            published=posted, velocity=views / (age + 2.0), detail=f"{views:,} views, {age:.0f}h old",
        ))
    return out
