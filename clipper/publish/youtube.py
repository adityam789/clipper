"""YouTube upload over the REST API with httpx: OAuth for a desktop app, then a resumable `videos.insert`.

No Google client library: the flow is small, and httpx keeps it testable with a mock transport.
Credentials come from `.env` (YT_CLIENT_ID, YT_CLIENT_SECRET); the token is stored in
data/youtube_token.json (mode 600, gitignored). Tokens and secrets are never put in error text.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import threading
import time
import webbrowser
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from clipper.config import Config

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
SCOPE = "https://www.googleapis.com/auth/youtube.upload"  # the default: upload only
SCOPE_MANAGE = "https://www.googleapis.com/auth/youtube"  # opt-in (`auth youtube --manage`): also edit videos
_MUTABLE_STATUS = ("privacyStatus", "embeddable", "license", "publicStatsViewable", "selfDeclaredMadeForKids", "containsSyntheticMedia")


class PublishError(RuntimeError):
    """Anything that stops an upload, phrased for the person at the terminal."""


# --- credentials and token ---------------------------------------------------------------------

def client_credentials() -> tuple[str, str]:
    cid, secret = os.environ.get("YT_CLIENT_ID", "").strip(), os.environ.get("YT_CLIENT_SECRET", "").strip()
    if not cid or not secret:
        raise PublishError(
            "YT_CLIENT_ID and YT_CLIENT_SECRET are not set. Create an OAuth client of type 'Desktop app' in the "
            "Google Cloud console (APIs & Services, Credentials), enable the YouTube Data API v3, and add both to .env. "
            "See docs/INSTALL.md."
        )
    return cid, secret


def token_path(cfg: Config) -> Path:
    return cfg.paths.data / "youtube_token.json"


def save_token(cfg: Config, token: dict) -> None:
    path = token_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(token))
    path.chmod(0o600)


def load_token(cfg: Config) -> dict:
    path = token_path(cfg)
    if not path.exists():
        raise PublishError("not signed in to YouTube yet. Run `clipper auth youtube` first.")
    return json.loads(path.read_text())


def can_manage(cfg: Config) -> bool:
    """True when the saved token was granted the broader permission needed to edit a video's visibility."""
    try:
        return SCOPE_MANAGE in str(load_token(cfg).get("scope", "")).split()
    except (PublishError, ValueError):
        return False


def _token_from(resp: httpx.Response, previous: dict | None = None, scope: str | None = None) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code != 200 or "access_token" not in body:
        reason = body.get("error_description") or body.get("error") or f"HTTP {resp.status_code}"
        hint = " Run `clipper auth youtube` again." if body.get("error") == "invalid_grant" else ""
        raise PublishError(f"Google refused the token request: {reason}.{hint}")
    return {
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token") or (previous or {}).get("refresh_token"),
        "expires_at": time.time() + int(body.get("expires_in", 3600)),
        "scope": body.get("scope") or scope or (previous or {}).get("scope", ""),
    }


def access_token(cfg: Config, client: httpx.Client, *, now: float | None = None) -> str:
    """A valid access token, refreshed (and saved) when it is about to expire."""
    token = load_token(cfg)
    if token.get("expires_at", 0) - (now or time.time()) > 60:
        return token["access_token"]
    if not token.get("refresh_token"):
        raise PublishError("the saved YouTube token cannot be refreshed. Run `clipper auth youtube` again.")
    cid, secret = client_credentials()
    resp = client.post(TOKEN_URL, data={
        "client_id": cid, "client_secret": secret, "grant_type": "refresh_token", "refresh_token": token["refresh_token"],
    })
    fresh = _token_from(resp, token)
    save_token(cfg, fresh)
    return fresh["access_token"]


# --- sign-in (desktop app flow with PKCE, loopback redirect) -------------------------------------

def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def auth_url(client_id: str, redirect_uri: str, challenge: str, state: str, scope: str = SCOPE) -> str:
    return AUTH_URL + "?" + urlencode({
        "client_id": client_id, "redirect_uri": redirect_uri, "response_type": "code", "scope": scope,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "access_type": "offline", "prompt": "consent",
    })


class _Catcher(BaseHTTPRequestHandler):
    """Receives the one redirect from Google on 127.0.0.1 and remembers its query."""

    def do_GET(self):  # noqa: N802
        self.server.result = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        ok = "code" in self.server.result
        self.send_response(200)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Clipper is signed in to YouTube. You can close this tab." if ok else b"Sign-in was not completed.")

    def log_message(self, *args):  # keep codes out of the terminal
        pass


def authorize(
    cfg: Config, client: httpx.Client, *, open_url: Callable[[str], object] = webbrowser.open, timeout: float = 180.0,
    say: Callable[[str], None] = lambda m: None, manage: bool = False,
) -> None:
    """Open the consent page, catch the redirect, exchange the code, save the token.

    `manage=True` asks for the broader permission that lets Clipper change an uploaded video's visibility."""
    scope = SCOPE_MANAGE if manage else SCOPE
    cid, secret = client_credentials()
    verifier, challenge = _pkce()
    state = secrets.token_urlsafe(16)
    server = HTTPServer(("127.0.0.1", 0), _Catcher)
    server.result = None
    server.timeout = 1.0
    redirect = f"http://127.0.0.1:{server.server_port}"
    url = auth_url(cid, redirect, challenge, state, scope)
    say(f"Opening your browser. If nothing opens, visit:\n{url}")
    threading.Thread(target=open_url, args=(url,), daemon=True).start()
    deadline = time.time() + timeout
    try:
        while server.result is None and time.time() < deadline:
            server.handle_request()
    finally:
        server.server_close()
    result = server.result
    if result is None:
        raise PublishError("sign-in timed out; nothing was saved. Run `clipper auth youtube` again.")
    if result.get("state") != state:
        raise PublishError("sign-in came back with the wrong state value, so it was ignored (possible forged redirect).")
    if "code" not in result:
        raise PublishError(f"Google did not grant access ({result.get('error', 'no code returned')}).")
    resp = client.post(TOKEN_URL, data={
        "client_id": cid, "client_secret": secret, "code": result["code"], "code_verifier": verifier,
        "grant_type": "authorization_code", "redirect_uri": redirect,
    })
    token = _token_from(resp, scope=scope)
    if not token["refresh_token"]:
        raise PublishError("Google returned no refresh token. Remove Clipper at myaccount.google.com/permissions and retry.")
    save_token(cfg, token)


# --- metadata and upload -------------------------------------------------------------------------

def build_metadata(
    *, title: str, description: str, hashtags: list[str], credits: str, category_id: str, privacy: str,
    synthetic: bool, made_for_kids: bool = False,
) -> dict:
    """The `videos.insert` body. The description always carries the footage credit and a voice disclosure."""
    parts = [description.strip(), credits.strip(), "Narration: text-to-speech.", "#Shorts"]
    tags, size = [], 0
    for tag in (h.lstrip("#") for h in hashtags):
        if tag and size + len(tag) + 1 <= 480:
            tags.append(tag)
            size += len(tag) + 1
    return {
        "snippet": {
            "title": title.strip()[:100], "description": "\n\n".join(p for p in parts if p)[:4900],
            "tags": tags, "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy, "selfDeclaredMadeForKids": made_for_kids,
            "containsSyntheticMedia": synthetic,
        },
    }


def upload_video(token: str, path: Path, metadata: dict, client: httpx.Client) -> str:
    """Resumable upload in two requests (the clips are a few MB). Returns the new video id."""
    size = path.stat().st_size
    headers = {"Authorization": f"Bearer {token}"}
    init = client.post(
        UPLOAD_URL, params={"uploadType": "resumable", "part": "snippet,status"}, json=metadata,
        headers={**headers, "X-Upload-Content-Length": str(size), "X-Upload-Content-Type": "video/mp4"},
    )
    _check(init, "starting the upload")
    location = init.headers.get("location")
    if not location:
        raise PublishError("YouTube did not return an upload address.")
    done = client.put(location, content=path.read_bytes(), headers={"Content-Type": "video/mp4", **headers})
    _check(done, "sending the video")
    try:
        return done.json()["id"]
    except (ValueError, KeyError) as exc:
        raise PublishError("YouTube accepted the upload but returned no video id; check YouTube Studio before retrying.") from exc


def get_stats(video_id: str, client: httpx.Client, *, token: str | None = None, api_key: str | None = None) -> dict:
    """Views, likes and comments. A bearer token (needs the manage permission) can read any of your videos; an API key
    can only read public and unlisted ones, so a private video has no numbers through it."""
    params = {"part": "statistics", "id": video_id}
    headers = {}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    elif api_key:
        params["key"] = api_key
    else:
        raise PublishError("no way to read numbers: set YT_API_KEY in .env, or sign in with `clipper auth youtube --manage`.")
    resp = client.get(VIDEOS_URL, params=params, headers=headers)
    _check(resp, "reading the numbers")
    items = resp.json().get("items") or []
    if not items:
        raise PublishError("YouTube shows no numbers for this video. If it is private, make it unlisted or public, or sign in with `clipper auth youtube --manage`.")
    st = items[0].get("statistics", {})
    return {k: int(st[k]) for k in ("viewCount", "likeCount", "commentCount") if k in st}


def get_privacy(token: str, video_id: str, client: httpx.Client) -> str:
    return _status(token, video_id, client)["privacyStatus"]


def _status(token: str, video_id: str, client: httpx.Client) -> dict:
    resp = client.get(VIDEOS_URL, params={"part": "status", "id": video_id}, headers={"Authorization": f"Bearer {token}"})
    _check(resp, "reading the video")
    items = resp.json().get("items") or []
    if not items:
        raise PublishError("that video is not on your channel any more (deleted, or a different account).")
    return items[0]["status"]


def set_privacy(token: str, video_id: str, privacy: str, client: httpx.Client) -> None:
    """Change visibility only. `videos.update` replaces the whole status part, so read it first and send back
    every setting that can be edited, unchanged, with just privacyStatus different."""
    status = {k: v for k, v in _status(token, video_id, client).items() if k in _MUTABLE_STATUS}
    status["privacyStatus"] = privacy
    resp = client.put(VIDEOS_URL, params={"part": "status"}, json={"id": video_id, "status": status},
                      headers={"Authorization": f"Bearer {token}"})
    _check(resp, "changing visibility")


def _check(resp: httpx.Response, what: str) -> None:
    if resp.status_code < 400:
        return
    try:
        err = resp.json().get("error", {})
        reason = (err.get("errors") or [{}])[0].get("reason", "")
        message = err.get("message", "")
    except ValueError:
        reason, message = "", ""
    if reason in ("quotaExceeded", "dailyLimitExceeded"):
        raise PublishError("the YouTube API quota is used up for today (an upload costs 1,600 of 10,000 units). Try tomorrow.")
    if reason == "insufficientPermissions" or "insufficient" in message.lower():
        raise PublishError("this sign-in cannot edit videos. Run `clipper auth youtube --manage` to allow it.")
    if resp.status_code == 401:
        raise PublishError("YouTube rejected the sign-in. Run `clipper auth youtube` again.")
    raise PublishError(f"YouTube error while {what}: HTTP {resp.status_code} {reason} {message}".strip())
