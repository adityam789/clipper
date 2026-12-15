"""Canned responses for the trend sources, all relative to a fixed NOW so tests are deterministic."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx

NOW = datetime(2026, 12, 4, 18, 0, tzinfo=timezone.utc)


def ts(hours_ago: float) -> int:
    return int((NOW - timedelta(hours=hours_ago)).timestamp())


HN_ITEMS = {
    1: {"id": 1, "type": "story", "title": "New quantum chip hits record qubit count", "url": "https://example.com/quantum", "score": 600, "descendants": 200, "time": ts(3)},
    2: {"id": 2, "type": "story", "title": "Ask HN: what do you use for notes?", "score": 50, "descendants": 90, "time": ts(10)},
    3: {"id": 3, "type": "story", "title": "Ancient story from last week", "url": "https://example.com/old", "score": 900, "time": ts(24 * 7)},
    4: {"id": 4, "type": "job", "title": "Company is hiring", "time": ts(2)},
    5: {"id": 5, "type": "story", "title": "Dead story", "dead": True, "score": 10, "time": ts(2)},
}


def wiki_payload(rows: dict[str, int]) -> dict:
    return {"items": [{"articles": [{"article": a, "views": v, "rank": i} for i, (a, v) in enumerate(rows.items(), 1)]}]}


WIKI_LATEST = {"Main_Page": 5_000_000, "Special:Search": 900_000, "Quantum_chip": 300_000,
               "Cartwheel_Galaxy": 90_000, "Steady_Page": 80_000, "Tiny_Page": 5_000}
WIKI_BEFORE = {"Main_Page": 5_100_000, "Quantum_chip": 100_000, "Steady_Page": 80_000}


def rss_xml(entries: list[tuple[str, float]], title: str = "Test Feed") -> str:
    items = "".join(
        f"<item><title>{t}</title><link>https://example.com/{abs(hash(t)) % 10**6}</link>"
        f"<pubDate>{format_datetime(NOW - timedelta(hours=h))}</pubDate></item>"
        for t, h in entries
    )
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>{items}</channel></rss>'


TECH_FEED = rss_xml([("Quantum chip sets qubit record", 5), ("Phone maker unveils foldable", 8), ("Old gadget review", 24 * 6)])
SCIENCE_FEED = rss_xml([("Webb telescope images Cartwheel Galaxy", 6), ("Fossil of new species found", 12)], "Science")


def reddit_payload(posts: list[dict]) -> dict:
    return {"data": {"children": [{"data": p} for p in posts]}}


REDDIT_POSTS = [
    {"title": "Quantum chip record announced", "score": 4000, "num_comments": 700, "created_utc": ts(4),
     "permalink": "/r/technology/comments/x/", "url_overridden_by_dest": "https://example.com/quantum"},
    {"title": "Stickied rules thread", "score": 9999, "stickied": True, "created_utc": ts(4), "permalink": "/r/technology/comments/y/"},
    {"title": "NSFW thing", "score": 500, "over_18": True, "created_utc": ts(4), "permalink": "/r/technology/comments/z/"},
    {"title": "Two week old post", "score": 100, "created_utc": ts(24 * 14), "permalink": "/r/technology/comments/w/"},
]


def youtube_payload() -> dict:
    return {"items": [
        {"id": "vid1", "snippet": {"title": "Quantum chip explained", "publishedAt": (NOW - timedelta(hours=10)).isoformat().replace("+00:00", "Z")},
         "statistics": {"viewCount": "900000"}},
        {"id": "vid2", "snippet": {"title": "Ancient upload", "publishedAt": (NOW - timedelta(days=30)).isoformat().replace("+00:00", "Z")},
         "statistics": {"viewCount": "5000000"}},
    ]}


def router(*, reddit_status: int = 200, feeds: dict[str, str] | None = None, youtube: bool = True):
    """An httpx.MockTransport handler that fakes every source by host and path."""
    feeds = feeds if feeds is not None else {"feeds.arstechnica.com": TECH_FEED, "www.theverge.com": TECH_FEED,
                                             "www.nasa.gov": SCIENCE_FEED, "www.sciencedaily.com": SCIENCE_FEED}
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        host, path = request.url.host, request.url.path
        if host == "hacker-news.firebaseio.com":
            if path.endswith("topstories.json"):
                return httpx.Response(200, json=list(HN_ITEMS))
            return httpx.Response(200, json=HN_ITEMS[int(path.split("/")[-1].split(".")[0])])
        if host == "wikimedia.org":
            day = path.rstrip("/").split("/")[-1]
            latest_day = f"{(NOW - timedelta(days=2)).day:02d}"
            return httpx.Response(200, json=wiki_payload(WIKI_LATEST if day == latest_day else WIKI_BEFORE))
        if host in feeds:
            return httpx.Response(200, content=feeds[host], headers={"content-type": "application/rss+xml"})
        if host == "www.reddit.com" and path == "/api/v1/access_token":
            return httpx.Response(200, json={"access_token": "tok"})
        if host in ("www.reddit.com", "oauth.reddit.com") and path.endswith("/top.json"):
            if reddit_status != 200:
                return httpx.Response(reddit_status, text="blocked")
            return httpx.Response(200, json=reddit_payload(REDDIT_POSTS))
        if host == "www.googleapis.com" and youtube:
            return httpx.Response(200, json=youtube_payload())
        return httpx.Response(404)

    handler.seen = seen
    return handler


def client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))
