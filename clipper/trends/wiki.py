"""Wikipedia most-viewed articles: yesterday against the day before shows what is surging."""

from __future__ import annotations

from datetime import datetime, timedelta

import httpx

from clipper.trends import SourceError, TrendItem

URL = "https://wikimedia.org/api/rest_v1/metrics/pageviews/top/en.wikipedia/all-access/{d:%Y}/{d:%m}/{d:%d}"
SKIP_PREFIXES = ("Special:", "Wikipedia:", "Help:", "Portal:", "File:", "Category:", "Talk:", "Template:")
SKIP_TITLES = {"Main_Page", "-"}
MIN_VIEWS = 20_000  # ignore small pages; ratios on tiny numbers are noise


def _top(client: httpx.Client, day: datetime) -> dict[str, int]:
    resp = client.get(URL.format(d=day))
    resp.raise_for_status()
    articles = resp.json()["items"][0]["articles"]
    return {
        a["article"]: a["views"]
        for a in articles
        if a["article"] not in SKIP_TITLES and not a["article"].startswith(SKIP_PREFIXES)
    }


def fetch_wikipedia(client: httpx.Client, now: datetime, limit: int = 30) -> list[TrendItem]:
    """Pageview data lags about a day, so compare (now-2d) with (now-3d)."""
    latest, before = now - timedelta(days=2), now - timedelta(days=3)
    try:
        today, prior = _top(client, latest), _top(client, before)
    except (httpx.HTTPError, KeyError, IndexError) as exc:
        raise SourceError(f"wikipedia: {exc}") from exc
    out = []
    for article, views in today.items():
        if views < MIN_VIEWS:
            continue
        growth = views / max(prior.get(article, MIN_VIEWS // 2), 1)  # absent from yesterday's top = new surge
        if growth <= 1.0:
            continue
        title = article.replace("_", " ")
        out.append(TrendItem(
            source="wikipedia", title=title, url=f"https://en.wikipedia.org/wiki/{article}",
            published=latest, velocity=growth * (views**0.5), detail=f"{views:,} views, x{growth:.1f} vs prior day",
        ))
    return sorted(out, key=lambda i: i.velocity, reverse=True)[:limit]
