"""Stage 1 entry point: collect from every enabled source, rank, and save Topic rows."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import httpx
from pydantic import BaseModel
from sqlalchemy.engine import Engine
from sqlmodel import select

from clipper.config import Config
from clipper.db import session_scope
from clipper.models import Topic
from clipper.trends import USER_AGENT, SourceError, TrendItem
from clipper.trends.hn import fetch_hn
from clipper.trends.reddit import fetch_reddit
from clipper.trends.rss import fetch_rss
from clipper.trends.score import RankedTopic, rank_topics, similar, tokens
from clipper.trends.wiki import fetch_wikipedia
from clipper.trends.youtube import fetch_youtube


class RadarResult(BaseModel):
    topics: list[RankedTopic]
    warnings: list[str]
    dropped_sensitive: int
    items_seen: int


def make_client() -> httpx.Client:
    return httpx.Client(timeout=15.0, follow_redirects=True, headers={"User-Agent": USER_AGENT})


def collect(cfg: Config, client: httpx.Client, now: datetime, days: float) -> tuple[list[TrendItem], list[str]]:
    """Every enabled source, one failure at a time: free endpoints break, so a failure only warns."""
    max_age = days * 24
    items: list[TrendItem] = []
    warnings: list[str] = []

    def attempt(fn, *args) -> bool:
        try:
            items.extend(fn(client, *args))
            return True
        except SourceError as exc:
            warnings.append(str(exc))
            return False

    if cfg.sources.hn:
        attempt(fetch_hn, now, max_age)
    if cfg.sources.wikipedia:
        attempt(fetch_wikipedia, now)
    if cfg.sources.youtube:
        attempt(fetch_youtube, now, max_age)
    reddit_ok = cfg.sources.reddit
    for niche in cfg.niches:
        for sub in niche.subreddits:
            if not reddit_ok:  # one refusal (blocked, rate limited) stops every later subreddit
                break
            reddit_ok = attempt(fetch_reddit, sub, now, max_age, niche.id)
        for feed in niche.rss:
            attempt(fetch_rss, feed, now, max_age, niche.id)
    return items, warnings


def save_topics(engine: Engine, topics: list[RankedTopic], now: datetime, lookback_days: float = 7) -> int:
    """Insert new topics; a story already stored (similar title, last week) is updated, not duplicated."""
    since = now - timedelta(days=lookback_days)
    changed = 0
    with session_scope(engine) as s:
        recent = [t for t in s.exec(select(Topic)).all() if _aware(t.first_seen) >= since]
        recent_tokens = [(t, tokens(t.title)) for t in recent]
        for topic in topics:
            match = next((t for t, tk in recent_tokens if similar(tk, tokens(topic.title))), None)
            if match:
                match.score = max(match.score, topic.score)
                match.sources = list(dict.fromkeys([*match.sources, *topic.urls]))
                match.niche = match.niche or topic.niche
                s.add(match)
            else:
                row = Topic(title=topic.title, niche=topic.niche, sources=topic.urls, score=topic.score,
                            first_seen=topic.first_seen)
                s.add(row)
                recent_tokens.append((row, tokens(row.title)))
            changed += 1
    return changed


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def run_radar(
    cfg: Config, engine: Engine | None, *, days: float = 2, niche: str | None = None, limit: int = 20,
    client: httpx.Client | None = None, now: datetime | None = None, save: bool = True,
) -> RadarResult:
    now = now or datetime.now(timezone.utc)
    if niche and niche not in {n.id for n in cfg.niches}:
        raise KeyError(f"unknown niche '{niche}'. Known: {', '.join(n.id for n in cfg.niches)}")
    items, warnings = collect(cfg, client or make_client(), now, days)
    topics, dropped = rank_topics(items, cfg.niches, cfg.blocklist, now)
    if niche:
        topics = [t for t in topics if t.niche == niche]
    topics = topics[:limit]
    if save and engine is not None and topics:
        save_topics(engine, topics, now)
    return RadarResult(topics=topics, warnings=warnings, dropped_sensitive=dropped, items_seen=len(items))
