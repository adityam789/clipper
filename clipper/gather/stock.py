"""Free stock B-roll from Pexels and Pixabay. Both licenses allow reuse without attribution;
we credit the creator on screen anyway, and record the license on every asset."""

from __future__ import annotations

from pathlib import Path

import httpx
from pydantic import BaseModel

from clipper.gather import USER_AGENT, GatherError

PEXELS_URL = "https://api.pexels.com/videos/search"
PIXABAY_URL = "https://pixabay.com/api/videos/"
MIN_SECONDS = 3.0  # shorter clips are not worth borrowing


class StockClip(BaseModel):
    provider: str  # pexels | pixabay
    stock_id: str
    page_url: str  # the clip's page: unique, shown as the asset url
    file_url: str
    creator: str | None = None
    duration: float = 0.0
    width: int = 0
    height: int = 0


def search_pexels(query: str, key: str, client: httpx.Client, n: int = 3) -> list[StockClip]:
    resp = _get(client, PEXELS_URL, "pexels", headers={"Authorization": key},
                params={"query": query, "per_page": max(n * 3, 5), "orientation": "portrait"})
    out: list[StockClip] = []
    for v in resp.get("videos") or []:
        files = [f for f in v.get("video_files") or [] if f.get("file_type") == "video/mp4" and f.get("link")]
        files = [f for f in files if 720 <= (f.get("height") or 0) <= 1920] or [f for f in files if (f.get("height") or 0) <= 1920]
        if not files or (v.get("duration") or 0) < MIN_SECONDS:
            continue
        best = max(files, key=lambda f: f.get("height") or 0)
        out.append(StockClip(
            provider="pexels", stock_id=str(v["id"]), page_url=v.get("url") or f"https://www.pexels.com/video/{v['id']}/",
            file_url=best["link"], creator=(v.get("user") or {}).get("name"), duration=float(v["duration"]),
            width=best.get("width") or 0, height=best.get("height") or 0,
        ))
    return out[:n]


def search_pixabay(query: str, key: str, client: httpx.Client, n: int = 3) -> list[StockClip]:
    resp = _get(client, PIXABAY_URL, "pixabay", params={"key": key, "q": query, "per_page": max(n * 3, 5), "safesearch": "true"})
    out: list[StockClip] = []
    for h in resp.get("hits") or []:
        sizes = h.get("videos") or {}
        pick = next((sizes[k] for k in ("large", "medium", "small") if (sizes.get(k) or {}).get("url")), None)
        if pick is None or (h.get("duration") or 0) < MIN_SECONDS:
            continue
        out.append(StockClip(
            provider="pixabay", stock_id=str(h["id"]), page_url=h.get("pageURL") or f"https://pixabay.com/videos/id-{h['id']}/",
            file_url=pick["url"], creator=h.get("user"), duration=float(h["duration"]),
            width=pick.get("width") or 0, height=pick.get("height") or 0,
        ))
    return out[:n]


def _get(client: httpx.Client, url: str, name: str, **kwargs) -> dict:
    headers = {"User-Agent": USER_AGENT, **kwargs.pop("headers", {})}
    try:
        resp = client.get(url, headers=headers, **kwargs)
        resp.raise_for_status()
        return resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise GatherError(f"{name}: {exc.__class__.__name__} {_redact(str(exc))}") from exc


def _redact(text: str) -> str:
    """API keys travel in query strings; keep them out of warnings and logs."""
    import re

    return re.sub(r"(key=)[^&\s'\"]+", r"\1***", text)


def download_stock(clip: StockClip, dest_dir: Path, client: httpx.Client) -> Path:
    """Download a stock clip once; an existing file is reused."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    path = dest_dir / f"{clip.provider}-{clip.stock_id}.mp4"
    if path.exists() and path.stat().st_size > 0:
        return path
    tmp = path.with_suffix(".part")
    try:
        with client.stream("GET", clip.file_url, headers={"User-Agent": USER_AGENT}, follow_redirects=True) as resp:
            resp.raise_for_status()
            with tmp.open("wb") as fh:
                for chunk in resp.iter_bytes():
                    fh.write(chunk)
    except httpx.HTTPError as exc:
        tmp.unlink(missing_ok=True)
        raise GatherError(f"{clip.provider} download {clip.stock_id}: {_redact(str(exc))}") from exc
    tmp.replace(path)
    return path
