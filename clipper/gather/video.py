"""Download a source video with yt-dlp and capture its license, creator and length."""

from __future__ import annotations

import re
from pathlib import Path

import httpx
from pydantic import BaseModel

from clipper.config import DownloadSettings
from clipper.gather import GatherError
from clipper.gather.license import classify_youtube_license


class SourceVideo(BaseModel):
    path: Path
    url: str
    video_id: str
    title: str
    creator: str | None = None
    license: str = "standard"
    license_text: str = ""
    duration: float = 0.0
    description: str = ""


class SourceTooLong(ValueError):
    pass


def fetch_video(url: str, dest_root: Path, settings: DownloadSettings) -> SourceVideo:
    """Download `url` (one video, no playlists) into dest_root/<video id>/. Reuses an existing file."""
    import yt_dlp

    base_opts = {"quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(base_opts) as probe_ydl:
        info = probe_ydl.extract_info(url, download=False)
    duration = float(info.get("duration") or 0)
    if duration > settings.max_minutes * 60:
        raise SourceTooLong(
            f"video is {duration / 60:.0f} min; limit is {settings.max_minutes:g} min (download.max_minutes). "
            "Clips need only a few seconds, so pick a shorter source."
        )

    folder = dest_root / info["id"]
    folder.mkdir(parents=True, exist_ok=True)
    existing = next((p for p in folder.glob(f"{info['id']}.mp4")), None)
    if existing is None:
        h = settings.max_height
        opts = {
            **base_opts,
            "outtmpl": str(folder / "%(id)s.%(ext)s"),
            "format": f"bv*[height<={h}][ext=mp4]+ba[ext=m4a]/b[height<={h}][ext=mp4]/bv*[height<={h}]+ba/b[height<={h}]",
            "merge_output_format": "mp4",
        }
        with yt_dlp.YoutubeDL(opts) as ydl:
            ydl.process_ie_result(info, download=True)
        existing = next(iter(sorted(folder.glob(f"{info['id']}.*"))), None)
        if existing is None:
            raise RuntimeError(f"yt-dlp finished but no file appeared in {folder}")

    return SourceVideo(
        path=existing,
        url=info.get("webpage_url") or url,
        video_id=info["id"],
        title=info.get("title") or info["id"],
        creator=info.get("uploader") or info.get("channel"),
        license=classify_youtube_license(info),
        license_text=info.get("license") or "",
        duration=duration,
        description=info.get("description") or "",
    )


# --- Creative Commons search (YouTube Data API) ------------------------------------------------

YT_API = "https://www.googleapis.com/youtube/v3"


class CCVideo(BaseModel):
    video_id: str
    url: str
    title: str
    channel: str | None = None
    duration: float = 0.0


def _iso_seconds(iso: str) -> float:
    m = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0.0
    d, h, mi, sec = (int(x or 0) for x in m.groups())
    return float(d * 86400 + h * 3600 + mi * 60 + sec)


def search_cc_videos(
    query: str, api_key: str, client: httpx.Client, *, limit: int = 5, max_minutes: float = 20.0
) -> list[CCVideo]:
    """Creative Commons (CC BY) YouTube videos for `query`, via the official API (about 101 quota units).

    search.list's videoLicense filter is trusted only as a first pass: each hit's license is read back from
    videos.list, and anything that is not 'creativeCommon' or is too long is dropped.
    """
    headers = {"x-goog-api-key": api_key}  # in a header, so it never lands in logs or error text
    try:
        found = client.get(f"{YT_API}/search", headers=headers, params={
            "part": "id", "type": "video", "videoLicense": "creativeCommon", "q": query,
            "maxResults": min(max(limit * 2, 5), 25), "safeSearch": "moderate",
        })
        found.raise_for_status()
        ids = [i["id"]["videoId"] for i in found.json().get("items") or [] if (i.get("id") or {}).get("videoId")]
        if not ids:
            return []
        details = client.get(f"{YT_API}/videos", headers=headers, params={
            "part": "snippet,contentDetails,status", "id": ",".join(ids),
        })
        details.raise_for_status()
        items = details.json().get("items") or []
    except (httpx.HTTPError, ValueError, KeyError) as exc:
        raise GatherError(f"youtube cc search: {exc.__class__.__name__} {exc}") from exc
    by_id = {v["id"]: v for v in items}
    out: list[CCVideo] = []
    for vid in ids:  # keep the API's relevance order
        v = by_id.get(vid)
        if not v or (v.get("status") or {}).get("license") != "creativeCommon":
            continue
        seconds = _iso_seconds((v.get("contentDetails") or {}).get("duration", ""))
        if not 0 < seconds <= max_minutes * 60:
            continue
        snip = v.get("snippet") or {}
        out.append(CCVideo(video_id=vid, url=f"https://www.youtube.com/watch?v={vid}", title=snip.get("title") or vid,
                           channel=snip.get("channelTitle"), duration=seconds))
    return out[:limit]
