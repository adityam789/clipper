"""Reddit top-of-day posts.

Reddit's public JSON is often blocked or rate limited for unauthenticated clients, so the
official route is preferred: a free "script" app (REDDIT_CLIENT_ID / REDDIT_CLIENT_SECRET)
using app-only OAuth. Without credentials we try the public endpoint once with an honest
User-Agent and report a clear message if it refuses.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone

import httpx

from clipper.trends import USER_AGENT, SourceError, TrendItem

TOKEN_URL = "https://www.reddit.com/api/v1/access_token"
PUBLIC = "https://www.reddit.com"
OAUTH = "https://oauth.reddit.com"


def _token(client: httpx.Client, client_id: str, secret: str) -> str:
    try:
        resp = client.post(
            TOKEN_URL, auth=(client_id, secret), data={"grant_type": "client_credentials"},
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        return resp.json()["access_token"]
    except (httpx.HTTPError, KeyError) as exc:
        raise SourceError(f"reddit: OAuth token request failed ({exc})") from exc


def fetch_reddit(
    client: httpx.Client, subreddit: str, now: datetime, max_age_hours: float, niche: str | None = None, limit: int = 25
) -> list[TrendItem]:
    cid, secret = os.environ.get("REDDIT_CLIENT_ID", "").strip(), os.environ.get("REDDIT_CLIENT_SECRET", "").strip()
    headers = {"User-Agent": USER_AGENT}
    base = PUBLIC
    if cid and secret:
        headers["Authorization"] = f"bearer {_token(client, cid, secret)}"
        base = OAUTH
    try:
        resp = client.get(f"{base}/r/{subreddit}/top.json", params={"t": "day", "limit": limit, "raw_json": 1}, headers=headers)
    except httpx.HTTPError as exc:
        raise SourceError(f"reddit r/{subreddit}: {exc}") from exc
    if resp.status_code in (401, 403, 429):
        hint = "" if cid else " Create a free script app at reddit.com/prefs/apps and set REDDIT_CLIENT_ID and REDDIT_CLIENT_SECRET."
        raise SourceError(f"reddit r/{subreddit}: HTTP {resp.status_code} (blocked or rate limited).{hint}")
    if resp.status_code >= 400:
        raise SourceError(f"reddit r/{subreddit}: HTTP {resp.status_code}")
    out = []
    for child in resp.json().get("data", {}).get("children", []):
        d = child["data"]
        if d.get("stickied") or d.get("over_18"):
            continue
        posted = datetime.fromtimestamp(d["created_utc"], tz=timezone.utc)
        age = (now - posted).total_seconds() / 3600
        if age > max_age_hours:
            continue
        out.append(TrendItem(
            source="reddit", title=d["title"], url=d.get("url_overridden_by_dest") or f"https://www.reddit.com{d['permalink']}",
            published=posted, velocity=d.get("score", 0) / (max(age, 0) + 2.0) ** 1.5, niche_hint=niche,
            detail=f"r/{subreddit}: {d.get('score', 0)} upvotes, {d.get('num_comments', 0)} comments",
        ))
    return out
