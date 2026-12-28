"""M9: YouTube sign-in and upload. Offline: every request goes to a mock transport; nothing reaches Google."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlmodel import Session, select
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper import publish as pub
from clipper.cli import app as cli_app
from clipper.db import session_scope
from clipper.models import Asset, Clip, ClipPlan, Upload, utcnow
from clipper.publish import youtube
from clipper.publish.youtube import PublishError
from clipper.review.app import create_app
from clipper.review import service
from tests.test_m6_montage import engine  # noqa: F401  (fixture)

VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"v" * 2000


@pytest.fixture(autouse=True)
def oauth_env(monkeypatch):
    monkeypatch.setenv("YT_CLIENT_ID", "client-id")
    monkeypatch.setenv("YT_CLIENT_SECRET", "client-secret")


def write_token(cfg, *, expires_in=3600, refresh="refresh-1"):
    youtube.save_token(cfg, {"access_token": "access-1", "refresh_token": refresh, "expires_at": time.time() + expires_in})


@pytest.fixture
def approved(cfg, engine):
    """An approved clip with a real (tiny) file and one stock asset."""
    path = cfg.paths.out / "clip.mp4"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(VIDEO_BYTES)
    with session_scope(engine) as s:
        asset = Asset(kind="stock", license="pexels", creator="Ana Lee", title="Chip", local_path="x.mp4", duration=12)
        s.add(asset)
        s.flush()
        plan = ClipPlan(
            mode="text_stock", hook="A coin sized chip holds two thousand qubits.", script="That beats every record.",
            title="A coin sized quantum chip", description="A new chip sets a qubit record.",
            hashtags=["#quantum", "#chips"], segments=[{"asset_id": asset.id, "start": 0.0, "end": 3.0}],
        )
        s.add(plan)
        s.flush()
        clip = Clip(plan_id=plan.id, path=str(path), duration=8.0, review_status="approved")
        s.add(clip)
        s.flush()
        return clip.id


class Google:
    """A mock of the three Google endpoints. Records every request."""

    def __init__(self, *, token_reply=None, init_status=200, put_reply=None):
        self.requests: list[httpx.Request] = []
        self.token_reply = token_reply
        self.init_status = init_status
        self.put_reply = put_reply or {"id": "vid123"}
        self.videos_error = False
        self.video_status = {
            "privacyStatus": "private", "publishAt": "2030-01-01T00:00:00Z", "embeddable": True, "publicStatsViewable": False,
            "license": "youtube", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True,
            "uploadStatus": "processed", "madeForKids": False,
        }

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json=self.token_reply or {"access_token": "access-2", "expires_in": 3600})
        if request.url.path == "/upload/youtube/v3/videos" and request.method == "POST":
            if self.init_status != 200:
                reason = [{"reason": "quotaExceeded"}] if self.init_status == 403 else []
                return httpx.Response(self.init_status, json={"error": {"message": "nope", "errors": reason}})
            return httpx.Response(200, headers={"location": "https://upload.example/session/1"})
        if request.url.host == "upload.example" and request.method == "PUT":
            return httpx.Response(200, json=self.put_reply)
        if request.url.path == "/youtube/v3/videos":
            if self.videos_error:
                return httpx.Response(403, json={"error": {"message": "Request had insufficient authentication scopes.",
                                                           "errors": [{"reason": "insufficientPermissions"}]}})
            if request.method == "GET":
                items = [{"id": "vid123", "status": self.video_status,
                           "statistics": {"viewCount": "12", "likeCount": "3", "commentCount": "1"}}] if self.video_status else []
                return httpx.Response(200, json={"items": items})
            if request.method == "PUT":
                self.video_status = json.loads(request.content)["status"]
                return httpx.Response(200, json={"id": "vid123"})
        return httpx.Response(404)

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self))


# --- metadata ----------------------------------------------------------------------------------

def test_metadata_carries_credits_disclosure_and_the_flags():
    m = youtube.build_metadata(
        title="T" * 120, description="About it.", hashtags=["#quantum", "chips", "#"], credits="Footage: Ana Lee (Pexels)",
        category_id="28", privacy="private", synthetic=False,
    )
    assert len(m["snippet"]["title"]) == 100 and m["snippet"]["tags"] == ["quantum", "chips"]
    d = m["snippet"]["description"]
    assert d.startswith("About it.") and "Footage: Ana Lee (Pexels)" in d and "Narration: text-to-speech." in d and d.endswith("#Shorts")
    assert m["status"] == {"privacyStatus": "private", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": False}
    assert youtube.build_metadata(title="Title", description="", hashtags=[], credits="", category_id="22",
                                  privacy="public", synthetic=True)["status"]["containsSyntheticMedia"] is True


def test_tags_stay_under_the_character_budget():
    m = youtube.build_metadata(title="Title", description="", hashtags=[f"#tag{i:03d}" + "x" * 30 for i in range(40)],
                               credits="", category_id="28", privacy="private", synthetic=False)
    assert sum(len(t) + 1 for t in m["snippet"]["tags"]) <= 480 and 0 < len(m["snippet"]["tags"]) < 40


# --- credentials and token ---------------------------------------------------------------------

def test_missing_client_credentials_explain_what_to_do(monkeypatch):
    monkeypatch.delenv("YT_CLIENT_SECRET")
    with pytest.raises(PublishError, match="YT_CLIENT_ID and YT_CLIENT_SECRET"):
        youtube.client_credentials()


def test_token_file_is_private_and_a_valid_token_is_reused(cfg):
    write_token(cfg)
    assert stat.S_IMODE(youtube.token_path(cfg).stat().st_mode) == 0o600
    g = Google()
    assert youtube.access_token(cfg, g.client()) == "access-1" and g.requests == []


def test_an_expiring_token_is_refreshed_and_saved(cfg):
    write_token(cfg, expires_in=10)
    g = Google()
    assert youtube.access_token(cfg, g.client()) == "access-2"
    body = parse_qs(g.requests[0].content.decode())
    assert body["grant_type"] == ["refresh_token"] and body["refresh_token"] == ["refresh-1"]
    saved = youtube.load_token(cfg)
    assert saved["access_token"] == "access-2" and saved["refresh_token"] == "refresh-1"  # the old refresh token is kept


def test_refresh_failures_say_to_sign_in_again(cfg):
    write_token(cfg, expires_in=0)
    g = Google(token_reply={"error": "invalid_grant", "error_description": "Token has been expired or revoked."})

    def bad(request):
        return httpx.Response(400, json=g.token_reply)

    with pytest.raises(PublishError, match="clipper auth youtube"):
        youtube.access_token(cfg, httpx.Client(transport=httpx.MockTransport(bad)))
    youtube.token_path(cfg).unlink()
    with pytest.raises(PublishError, match="not signed in"):
        youtube.access_token(cfg, g.client())


# --- sign-in -----------------------------------------------------------------------------------

def browser(code="the-code", state=None):
    """A stand-in browser: opens the consent URL's redirect with a code, like Google would."""
    seen = {}

    def open_url(url):
        q = parse_qs(urlparse(url).query)
        seen.update({k: v[0] for k, v in q.items()})
        httpx.get(q["redirect_uri"][0], params={"code": code, "state": state or q["state"][0]})

    open_url.seen = seen
    return open_url


def test_sign_in_uses_pkce_and_saves_the_token(cfg):
    g = Google(token_reply={"access_token": "a", "refresh_token": "r", "expires_in": 3600})
    opener = browser()
    youtube.authorize(cfg, g.client(), open_url=opener, timeout=10)
    seen = opener.seen
    assert seen["scope"] == youtube.SCOPE and seen["code_challenge_method"] == "S256" and seen["access_type"] == "offline"
    assert seen["redirect_uri"].startswith("http://127.0.0.1:")
    exchange = parse_qs(g.requests[0].content.decode())
    assert exchange["code"] == ["the-code"] and exchange["redirect_uri"] == [seen["redirect_uri"]]
    challenge = base64.urlsafe_b64encode(hashlib.sha256(exchange["code_verifier"][0].encode()).digest()).rstrip(b"=").decode()
    assert challenge == seen["code_challenge"]  # the verifier matches what the consent page was given
    assert youtube.load_token(cfg)["refresh_token"] == "r"


def test_sign_in_ignores_a_redirect_with_the_wrong_state(cfg):
    g = Google(token_reply={"access_token": "a", "refresh_token": "r", "expires_in": 3600})
    with pytest.raises(PublishError, match="wrong state"):
        youtube.authorize(cfg, g.client(), open_url=browser(state="forged"), timeout=10)
    assert g.requests == [] and not youtube.token_path(cfg).exists()


def test_sign_in_without_a_refresh_token_or_in_time_fails_cleanly(cfg):
    g = Google(token_reply={"access_token": "a", "expires_in": 3600})
    with pytest.raises(PublishError, match="no refresh token"):
        youtube.authorize(cfg, g.client(), open_url=browser(), timeout=10)
    with pytest.raises(PublishError, match="timed out"):
        youtube.authorize(cfg, g.client(), open_url=lambda url: None, timeout=1.5)


# --- the upload request -------------------------------------------------------------------------

def test_upload_is_a_resumable_two_step_request(cfg, tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(VIDEO_BYTES)
    g = Google()
    meta = youtube.build_metadata(title="Title", description="d", hashtags=["#a"], credits="", category_id="28",
                                  privacy="private", synthetic=False)
    assert youtube.upload_video("tok", video, meta, g.client()) == "vid123"
    init, put = g.requests
    assert init.url.params["uploadType"] == "resumable" and init.url.params["part"] == "snippet,status"
    assert init.headers["authorization"] == "Bearer tok" and init.headers["x-upload-content-length"] == str(len(VIDEO_BYTES))
    assert json.loads(init.content)["status"]["privacyStatus"] == "private"
    assert put.content == VIDEO_BYTES and put.url.host == "upload.example"


def test_upload_errors_are_explained_without_leaking_the_token(tmp_path):
    video = tmp_path / "v.mp4"
    video.write_bytes(VIDEO_BYTES)
    with pytest.raises(PublishError, match="quota is used up") as exc:
        youtube.upload_video("secret-token", video, {}, Google(init_status=403).client())
    assert "secret-token" not in str(exc.value)
    with pytest.raises(PublishError, match="clipper auth youtube"):
        youtube.upload_video("t", video, {}, Google(init_status=401).client())
    with pytest.raises(PublishError, match="no video id"):
        youtube.upload_video("t", video, {}, Google(put_reply={"nope": 1}).client())


# --- publishing a clip (guard 6) ----------------------------------------------------------------

def test_only_approved_clips_can_be_uploaded(cfg, engine, approved):
    write_token(cfg)
    for status in ("pending", "rejected"):
        service.set_status(engine, approved, status)
        g = Google()
        with pytest.raises(PublishError, match=f"is {status}, not approved"):
            pub.publish_clip(cfg, engine, approved, client=g.client())
        assert g.requests == []  # nothing was sent


def test_a_publish_uploads_records_and_credits(cfg, engine, approved):
    write_token(cfg)
    g = Google()
    result = pub.publish_clip(cfg, engine, approved, client=g.client())
    assert result.video_id == "vid123" and result.url == "https://www.youtube.com/shorts/vid123" and not result.dry_run
    desc = result.metadata["snippet"]["description"]
    assert "Footage: Ana Lee (Pexels)" in desc and result.metadata["status"]["privacyStatus"] == "private"
    with Session(engine) as s:
        up = s.exec(select(Upload)).one()
    assert (up.clip_id, up.platform, up.platform_id) == (approved, "youtube", "vid123") and up.posted_at is not None
    assert service.clip_view(cfg, engine, approved).uploaded == result.url


def test_a_clip_is_never_uploaded_twice(cfg, engine, approved):
    write_token(cfg)
    pub.publish_clip(cfg, engine, approved, client=Google().client())
    g = Google()
    with pytest.raises(PublishError, match="already uploaded: https://www.youtube.com/shorts/vid123"):
        pub.publish_clip(cfg, engine, approved, client=g.client())
    assert g.requests == []


def test_privacy_and_synthetic_overrides(cfg, engine, approved):
    write_token(cfg)
    r = pub.publish_clip(cfg, engine, approved, client=Google().client(), privacy="unlisted", synthetic=True)
    assert r.metadata["status"]["privacyStatus"] == "unlisted" and r.metadata["status"]["containsSyntheticMedia"] is True
    with pytest.raises(PublishError, match="privacy must be"):
        pub.publish_clip(cfg, engine, approved, privacy="everyone")


def test_dry_run_shows_the_upload_and_sends_nothing(cfg, engine, approved):
    g = Google()
    r = pub.publish_clip(cfg, engine, approved, client=g.client(), dry_run=True)  # no token needed either
    assert r.dry_run and r.video_id is None and r.metadata["snippet"]["title"] == "A coin sized quantum chip"
    assert g.requests == []
    with Session(engine) as s:
        assert s.exec(select(Upload)).all() == []


def test_a_missing_file_and_sensitive_text_stop_the_upload(cfg, engine, approved):
    write_token(cfg)
    with session_scope(engine) as s:
        plan = s.get(ClipPlan, s.get(Clip, approved).plan_id)
        plan.script = "The lawsuit changes everything."
        s.add(plan)
    g = Google()
    with pytest.raises(PublishError, match="not uploading: the text .*legal keyword 'lawsuit'"):
        pub.publish_clip(cfg, engine, approved, client=g.client())
    with session_scope(engine) as s:
        clip = s.get(Clip, approved)
        clip.path = "gone.mp4"
        s.add(clip)
    with pytest.raises(PublishError, match="file for clip .* is missing"):
        pub.publish_clip(cfg, engine, approved, client=g.client())
    assert g.requests == []


def test_the_daily_upload_limit_holds(cfg, engine, approved):
    write_token(cfg)
    cfg.settings.publish.youtube.max_uploads_per_day = 1
    with session_scope(engine) as s:
        s.add(Upload(clip_id=999, platform="youtube", platform_id="old", posted_at=utcnow()))
        s.add(Upload(clip_id=998, platform="youtube", platform_id="ancient", posted_at=utcnow().replace(year=2020)))
    assert pub.uploads_last_24h(engine) == 1
    g = Google()
    with pytest.raises(PublishError, match="1 uploads in the last 24 hours"):
        pub.publish_clip(cfg, engine, approved, client=g.client())
    assert g.requests == []
    assert pub.publish_clip(cfg, engine, approved, client=g.client(), dry_run=True).dry_run  # a dry run is not an upload


def test_next_approved_skips_uploaded_and_unapproved_clips(cfg, engine, approved):
    assert pub.next_approved(engine) == approved
    with session_scope(engine) as s:
        s.add(Upload(clip_id=approved, platform="youtube", platform_id="v", posted_at=utcnow()))
    assert pub.next_approved(engine) is None
    other = None
    with session_scope(engine) as s:
        c = Clip(plan_id=1, path="x.mp4", duration=1, review_status="pending")
        s.add(c)
        s.flush()
        other = c.id
    assert pub.next_approved(engine) is None and other


# --- CLI ---------------------------------------------------------------------------------------

def test_cli_publish_dry_run_and_refusals(cfg, engine, approved, monkeypatch):
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    config_mod.get_config.cache_clear()
    runner = CliRunner()
    try:
        dry = runner.invoke(cli_app, ["publish", "--clip", str(approved), "--dry-run"])
        assert dry.exit_code == 0 and "nothing was sent" in dry.output and '"privacyStatus": "private"' in dry.output
        both = runner.invoke(cli_app, ["publish", "--clip", "1", "--next"])
        assert both.exit_code == 1 and "exactly one" in both.output
        service.set_status(engine, approved, "pending")
        refused = runner.invoke(cli_app, ["publish", "--clip", str(approved)])
        assert refused.exit_code == 1 and "not approved" in refused.output
        none = runner.invoke(cli_app, ["publish", "--next"])
        assert none.exit_code == 1 and "no approved clip" in none.output
        assert runner.invoke(cli_app, ["uploads"]).exit_code == 1  # nothing uploaded yet
    finally:
        config_mod.get_config.cache_clear()


def test_uploads_command_lists_rows(tmp_path, monkeypatch):
    from clipper.db import get_engine, init_db

    monkeypatch.setenv("CLIPPER_HOME", str(tmp_path))
    config_mod.get_config.cache_clear()
    try:
        empty = CliRunner().invoke(cli_app, ["uploads"])
        assert empty.exit_code != 0 and "nothing uploaded yet" in empty.output

        engine_ = get_engine(config_mod.get_config().paths.db)
        init_db(engine_)
        with session_scope(engine_) as s:
            s.add(Upload(clip_id=7, platform="youtube", platform_id="abc123", posted_at=utcnow()))
        shown = CliRunner().invoke(cli_app, ["uploads"])
        assert shown.exit_code == 0, shown.output
        assert "youtube.com/shorts/abc123" in shown.output.replace("\n", "")
    finally:
        config_mod.get_config.cache_clear()


# --- publishing from the review page -------------------------------------------------------------

def web(cfg, engine, google=None):
    google = google or Google()
    return TestClient(create_app(cfg, engine, http_client=google.client()), base_url="http://127.0.0.1:8765"), google


def test_page_preview_is_a_dry_run_that_sends_nothing(cfg, engine, approved):
    client, google = web(cfg, engine)
    r = client.post(f"/api/clips/{approved}/publish", json={})  # dry_run defaults to true
    assert r.status_code == 200 and r.json()["dry_run"] is True and r.json()["metadata"]["status"]["privacyStatus"] == "private"
    assert google.requests == []
    view = client.get(f"/api/clips/{approved}").json()
    assert view["publish_privacy"] == "private" and view["publish_synthetic"] is False and view["uploaded"] is None


def test_page_upload_records_it_and_cannot_repeat(cfg, engine, approved):
    write_token(cfg)
    client, google = web(cfg, engine)
    r = client.post(f"/api/clips/{approved}/publish", json={"dry_run": False, "privacy": "unlisted", "synthetic": True})
    assert r.status_code == 200, r.text
    assert r.json()["url"] == "https://www.youtube.com/shorts/vid123"
    assert r.json()["metadata"]["status"]["privacyStatus"] == "unlisted" and r.json()["metadata"]["status"]["containsSyntheticMedia"] is True
    assert client.get(f"/api/clips/{approved}").json()["uploaded"].endswith("vid123")
    again = client.post(f"/api/clips/{approved}/publish", json={"dry_run": False})
    assert again.status_code == 400 and "already uploaded" in again.json()["detail"]
    assert sum(1 for q in google.requests if q.method == "PUT") == 1


def test_page_refuses_unapproved_clips_and_bad_requests(cfg, engine, approved):
    write_token(cfg)
    client, google = web(cfg, engine)
    service.set_status(engine, approved, "pending")
    r = client.post(f"/api/clips/{approved}/publish", json={"dry_run": False})
    assert r.status_code == 400 and "not approved" in r.json()["detail"]
    service.set_status(engine, approved, "approved")
    assert client.post(f"/api/clips/{approved}/publish", json={"privacy": "friends"}).status_code == 400
    assert client.post("/api/clips/999/publish", json={}).status_code == 400
    public = client.post(f"/api/clips/{approved}/publish", json={"dry_run": False, "privacy": "public"})
    assert public.status_code == 400 and "confirm_public" in public.json()["detail"]
    assert google.requests == []


def test_page_upload_needs_a_same_origin_json_request(cfg, engine, approved):
    write_token(cfg)
    client, google = web(cfg, engine)
    evil = client.post(f"/api/clips/{approved}/publish", json={"dry_run": False}, headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    form = client.post(f"/api/clips/{approved}/publish", data={"dry_run": "false"})
    assert form.status_code == 415
    assert google.requests == []


def test_page_explains_a_missing_sign_in(cfg, engine, approved):
    client, _ = web(cfg, engine)  # no token file
    r = client.post(f"/api/clips/{approved}/publish", json={"dry_run": False})
    assert r.status_code == 400 and "auth youtube" in r.json()["detail"]


# --- changing visibility after upload ------------------------------------------------------------

def uploaded_clip(cfg, engine, approved, *, manage=True):
    """An approved clip that is already on YouTube, with a token that may or may not allow editing."""
    youtube.save_token(cfg, {"access_token": "access-1", "refresh_token": "r", "expires_at": time.time() + 3600,
                             "scope": youtube.SCOPE_MANAGE if manage else youtube.SCOPE})
    with session_scope(engine) as s:
        s.add(Upload(clip_id=approved, platform="youtube", platform_id="vid123", posted_at=utcnow()))
    return approved


def test_sign_in_asks_for_the_broader_permission_only_when_told_to(cfg):
    g = Google(token_reply={"access_token": "a", "refresh_token": "r", "expires_in": 3600})
    plain, wide = browser(), browser()
    youtube.authorize(cfg, g.client(), open_url=plain, timeout=10)
    assert plain.seen["scope"] == youtube.SCOPE and not youtube.can_manage(cfg)
    youtube.authorize(cfg, g.client(), open_url=wide, timeout=10, manage=True)
    assert wide.seen["scope"] == youtube.SCOPE_MANAGE and youtube.can_manage(cfg)


def test_a_refresh_keeps_the_granted_scope(cfg):
    youtube.save_token(cfg, {"access_token": "old", "refresh_token": "r", "expires_at": 0, "scope": youtube.SCOPE_MANAGE})
    youtube.access_token(cfg, Google().client())
    assert youtube.can_manage(cfg)


def test_changing_visibility_keeps_every_other_setting(cfg, engine, approved):
    uploaded_clip(cfg, engine, approved)
    g = Google()
    assert pub.current_visibility(cfg, engine, approved, client=g.client()) == "private"
    pub.set_visibility(cfg, engine, approved, "public", client=g.client())
    sent = g.video_status
    assert sent["privacyStatus"] == "public"
    assert sent["embeddable"] is True and sent["license"] == "youtube" and sent["containsSyntheticMedia"] is True
    assert "uploadStatus" not in sent and "madeForKids" not in sent  # read-only fields are not sent back


def test_visibility_needs_the_broader_sign_in(cfg, engine, approved):
    uploaded_clip(cfg, engine, approved, manage=False)
    g = Google()
    with pytest.raises(PublishError, match="--manage"):
        pub.set_visibility(cfg, engine, approved, "unlisted", client=g.client())
    assert g.requests == []
    g.videos_error = True  # and if Google itself says the scope is too small
    youtube.save_token(cfg, {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600, "scope": youtube.SCOPE_MANAGE})
    with pytest.raises(PublishError, match="--manage"):
        pub.set_visibility(cfg, engine, approved, "unlisted", client=g.client())


def test_a_clip_that_is_no_longer_approved_cannot_be_made_more_visible(cfg, engine, approved):
    uploaded_clip(cfg, engine, approved)
    service.set_status(engine, approved, "rejected")
    g = Google()
    with pytest.raises(PublishError, match="not approved"):
        pub.set_visibility(cfg, engine, approved, "public", client=g.client())
    pub.set_visibility(cfg, engine, approved, "private", client=g.client())  # hiding it is always allowed


def test_visibility_of_a_clip_that_was_never_uploaded(cfg, engine, approved):
    youtube.save_token(cfg, {"access_token": "a", "refresh_token": "r", "expires_at": time.time() + 3600, "scope": youtube.SCOPE_MANAGE})
    with pytest.raises(PublishError, match="not on YouTube"):
        pub.set_visibility(cfg, engine, approved, "public", client=Google().client())


def test_page_shows_and_changes_visibility(cfg, engine, approved):
    uploaded_clip(cfg, engine, approved)
    client, google = web(cfg, engine)
    assert client.get(f"/api/clips/{approved}/visibility").json() == {"can_manage": True, "privacy": "private", "error": None}
    no = client.post(f"/api/clips/{approved}/visibility", json={"privacy": "public"})
    assert no.status_code == 400 and "confirm_public" in no.json()["detail"]
    assert google.video_status["privacyStatus"] == "private"
    ok = client.post(f"/api/clips/{approved}/visibility", json={"privacy": "public", "confirm_public": True})
    assert ok.status_code == 200 and google.video_status["privacyStatus"] == "public"
    assert client.post(f"/api/clips/{approved}/visibility", json={"privacy": "friends"}).status_code == 400
    forged = client.post(f"/api/clips/{approved}/visibility", json={"privacy": "private"}, headers={"Origin": "https://evil.example"})
    assert forged.status_code == 403


def test_page_reports_visibility_problems_instead_of_failing(cfg, engine, approved):
    client, _ = web(cfg, engine)  # never uploaded, no token
    body = client.get(f"/api/clips/{approved}/visibility").json()
    assert body["privacy"] is None and body["can_manage"] is False and "not on YouTube" in body["error"]


# --- the Uploaded tab ----------------------------------------------------------------------------

def test_uploaded_clips_move_out_of_approved_into_their_own_queue(cfg, engine, approved):
    assert service.counts(engine)["approved"] == 1 and service.counts(engine)["uploaded"] == 0
    uploaded_clip(cfg, engine, approved)
    assert service.counts(engine) == {"pending": 0, "approved": 0, "rejected": 0, "uploaded": 1}
    assert service.list_clips(engine, "approved") == []
    row = service.list_clips(engine, "uploaded")[0]
    assert row["id"] == approved and row["status"] == "uploaded" and row["uploaded_at"]


def test_the_uploads_summary_adds_up(cfg, engine, approved):
    empty = service.uploads_summary(cfg, engine)
    assert empty["total"] == 0 and len(empty["per_day"]) == 14 and empty["avg_duration"] == 0
    uploaded_clip(cfg, engine, approved)
    s = service.uploads_summary(cfg, engine)
    assert s["total"] == 1 and s["last_24h"] == 1 and s["quota_used_estimate"] == 1600
    assert s["per_day"][-1]["count"] == 1 and sum(d["count"] for d in s["per_day"]) == 1
    assert s["by_mode"] == {"text_stock": 1} and s["footage_seconds_by_license"] == {"pexels": 3.0}
    assert s["avg_duration"] == 8.0 and s["first_upload"] and s["last_upload"]


def test_page_reads_live_numbers_with_the_api_key_when_the_token_is_upload_only(cfg, engine, approved, monkeypatch):
    uploaded_clip(cfg, engine, approved, manage=False)
    monkeypatch.setenv("YT_API_KEY", "key-123")
    client, google = web(cfg, engine)
    body = client.get(f"/api/clips/{approved}/stats").json()
    assert body == {"stats": {"viewCount": 12, "likeCount": 3, "commentCount": 1}, "error": None}
    req = google.requests[-1]
    assert req.url.params["key"] == "key-123" and "authorization" not in req.headers


def test_page_reads_numbers_with_the_token_when_it_may_manage(cfg, engine, approved, monkeypatch):
    uploaded_clip(cfg, engine, approved)
    monkeypatch.delenv("YT_API_KEY", raising=False)
    client, google = web(cfg, engine)
    assert client.get(f"/api/clips/{approved}/stats").json()["stats"]["viewCount"] == 12
    assert google.requests[-1].headers["authorization"] == "Bearer access-1" and "key" not in google.requests[-1].url.params


def test_numbers_explain_what_is_missing_and_never_echo_the_key(cfg, engine, approved, monkeypatch):
    uploaded_clip(cfg, engine, approved, manage=False)
    monkeypatch.delenv("YT_API_KEY", raising=False)
    client, google = web(cfg, engine)
    assert "YT_API_KEY" in client.get(f"/api/clips/{approved}/stats").json()["error"]
    monkeypatch.setenv("YT_API_KEY", "key-123")
    google.video_status = None  # what an API key sees for a private video
    err = client.get(f"/api/clips/{approved}/stats").json()["error"]
    assert "no numbers" in err and "key-123" not in err
    assert client.get("/api/uploads/summary").json()["total"] == 1
