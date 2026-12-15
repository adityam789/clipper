"""Fetch article text with trafilatura. It is context for the writer, never republished."""

from __future__ import annotations

import re
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel

from clipper.gather import USER_AGENT, GatherError

# Discussion pages and video pages carry no article body worth extracting.
SKIP_HOSTS = ("reddit.com", "news.ycombinator.com", "youtube.com", "youtu.be", "x.com", "twitter.com")


class Article(BaseModel):
    url: str
    title: str
    author: str | None = None
    site: str | None = None
    published: str | None = None
    text: str


def is_article_url(url: str) -> bool:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    return not any(host == h or host.endswith("." + h) for h in SKIP_HOSTS)


def fetch_article(url: str, client: httpx.Client, max_chars: int = 8000) -> Article:
    """Download `url` and extract the main text. Raises GatherError when nothing readable comes back."""
    import trafilatura

    try:
        resp = client.get(url, headers={"User-Agent": USER_AGENT}, follow_redirects=True)
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        raise GatherError(f"article {url}: {exc}") from exc
    doc = trafilatura.bare_extraction(resp.text, url=str(resp.url), with_metadata=True, include_comments=False)
    text = re.sub(r"\n{3,}", "\n\n", (getattr(doc, "text", None) or "").strip()) if doc else ""
    if len(text.split()) < 40:
        raise GatherError(f"article {url}: no readable article text found (paywall, script-rendered page or not an article)")
    if len(text) > max_chars:
        text = text[:max_chars].rsplit(" ", 1)[0] + " ..."
    return Article(
        url=str(resp.url), title=(doc.title or urlparse(url).hostname or url).strip(), author=doc.author or None,
        site=doc.sitename or None, published=str(doc.date) if getattr(doc, "date", None) else None, text=text,
    )
