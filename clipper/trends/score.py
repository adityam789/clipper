"""Velocity scoring, cross-source agreement, dedupe, niche tagging and the sensitive-topic blocklist."""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime

from pydantic import BaseModel

from clipper.config import Niche
from clipper.trends import TrendItem

STOPWORDS = frozenset(
    "a an the and or but of to in on at for with from by as is are was were be been it its this that these those "
    "how why what when who will can new says say after over into about up out you your we our they their he she "
    "his her not no more than just".split()
)


# Wikipedia's most-viewed list is mostly bare article names (people, films), useful as
# corroboration for a story other sources carry, but weak as a topic on its own.
SOURCE_WEIGHT = {"wikipedia": 0.5}


def tokens(title: str) -> frozenset[str]:
    words = re.findall(r"[a-z0-9]+", title.lower())
    return frozenset(w for w in words if w not in STOPWORDS and len(w) > 2)


def similar(a: frozenset[str], b: frozenset[str]) -> bool:
    """Same story told twice: at least 2 shared significant words and 60% of the shorter title."""
    shared = len(a & b)
    return shared >= 2 and shared / max(min(len(a), len(b)), 1) >= 0.6


class RankedTopic(BaseModel):
    title: str
    niche: str | None
    score: float
    source_names: list[str]
    urls: list[str]
    first_seen: datetime
    detail: str = ""


def normalize_per_source(items: list[TrendItem]) -> list[float]:
    """Rank-based 0..1 momentum within each source, so Reddit points and Wikipedia ratios compare.

    A source with only a few items is damped so one lonely item cannot outrank a busy source's best.
    """
    by_source: dict[str, list[int]] = {}
    for i, item in enumerate(items):
        by_source.setdefault(item.source, []).append(i)
    out = [0.0] * len(items)
    for idxs in by_source.values():
        ordered = sorted(idxs, key=lambda i: items[i].velocity, reverse=True)
        n = len(ordered)
        damp = min(1.0, n / 5)
        for rank, i in enumerate(ordered):
            out[i] = (n - rank) / n * damp
    return out


def _cluster(items: list[TrendItem]) -> list[list[int]]:
    """Single-link clustering of near-identical titles (union-find)."""
    toks = [tokens(i.title) for i in items]
    parent = list(range(len(items)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i in range(len(items)):
        for j in range(i + 1, len(items)):
            if similar(toks[i], toks[j]):
                parent[find(j)] = find(i)
    groups: dict[int, list[int]] = {}
    for i in range(len(items)):
        groups.setdefault(find(i), []).append(i)
    return list(groups.values())


def tag_niche(text: str, hints: list[str], niches: list[Niche]) -> str | None:
    """Feed hints win; otherwise the niche whose keywords match most. None means general."""
    if hints:
        return Counter(hints).most_common(1)[0][0]
    padded = f" {' '.join(re.findall(r'[a-z0-9]+', text.lower()))} "
    best, best_hits = None, 0
    for niche in niches:
        hits = sum(1 for kw in niche.keywords if f" {kw.lower()} " in padded)
        if hits > best_hits:
            best, best_hits = niche.id, hits
    return best


def blocked_by(text: str, blocklist: list[str]) -> str | None:
    low = text.lower()
    return next((b for b in blocklist if b in low), None)


def rank_topics(
    items: list[TrendItem], niches: list[Niche], blocklist: list[str], now: datetime
) -> tuple[list[RankedTopic], int]:
    """Cluster, score and sort. Returns (topics best first, number dropped by the blocklist)."""
    norms = normalize_per_source(items)
    topics: list[RankedTopic] = []
    dropped = 0
    for group in _cluster(items):
        # Raw velocities are not comparable across sources, so lead with the best normalised score,
        # and prefer a real headline over a bare Wikipedia article name.
        members = sorted(group, key=lambda i: (items[i].source != "wikipedia", norms[i]), reverse=True)
        lead = items[members[0]]
        text = " ".join(items[i].title for i in members)
        if blocked_by(text, blocklist):
            dropped += 1
            continue
        best_per_source: dict[str, float] = {}
        for i in members:
            weighted = norms[i] * SOURCE_WEIGHT.get(items[i].source, 1.0)
            best_per_source[items[i].source] = max(best_per_source.get(items[i].source, 0.0), weighted)
        # Summing the best score per distinct source rewards cross-source agreement.
        score = sum(best_per_source.values())
        stamps = [items[i].published for i in members if items[i].published]
        topics.append(RankedTopic(
            title=lead.title,
            niche=tag_niche(text, [items[i].niche_hint for i in members if items[i].niche_hint], niches),
            score=round(score, 4),
            source_names=sorted(best_per_source),
            urls=list(dict.fromkeys(items[i].url for i in members)),
            first_seen=min(stamps) if stamps else now,
            detail=lead.detail,
        ))
    topics.sort(key=lambda t: t.score, reverse=True)
    return topics, dropped
