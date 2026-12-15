"""M5: gatherer with licenses. Everything is mocked: no network, no real downloads."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from sqlmodel import select
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper import pipeline
from clipper.cli import app
from clipper.db import get_engine, init_db, session_scope
from clipper.gather import GatherError
from clipper.gather.articles import fetch_article, is_article_url
from clipper.gather.rules import ThirdPartyLimit, check_pieces, source_cap
from clipper.gather.stock import download_stock, search_pexels, search_pixabay
from clipper.gather.video import SourceVideo, _iso_seconds, search_cc_videos
from clipper.models import Asset, ClipPlan, Segment, Topic
from tests.helpers import fake_synth

BODY = " ".join(
    "Researchers said on Tuesday that the new chip packs two thousand qubits into a device the size of a coin."
    for _ in range(3)
)
ARTICLE_HTML = (
    "<html><head><title>Quantum chip sets record - Example News</title><meta name='author' content='Jane Doe'></head>"
    f"<body><nav>Menu Home About</nav><article><h1>Quantum chip sets record</h1><p>{BODY}</p><p>{BODY}</p></article></body></html>"
)
FILE_BYTES = b"not-really-a-video"


def pexels_json():
    return {"videos": [
        {"id": 11, "url": "https://www.pexels.com/video/chip-11/", "duration": 12, "user": {"name": "Ana Lee"},
         "video_files": [
             {"file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn.pexels.test/11-hd.mp4"},
             {"file_type": "video/mp4", "width": 2160, "height": 3840, "link": "https://cdn.pexels.test/11-4k.mp4"},
             {"file_type": "video/webm", "width": 1080, "height": 1920, "link": "https://cdn.pexels.test/11.webm"}]},
        {"id": 12, "url": "https://www.pexels.com/video/blink-12/", "duration": 1, "user": {"name": "Too Short"},
         "video_files": [{"file_type": "video/mp4", "width": 1080, "height": 1920, "link": "https://cdn.pexels.test/12.mp4"}]},
    ]}


def pixabay_json():
    return {"hits": [
        {"id": 21, "pageURL": "https://pixabay.com/videos/id-21/", "duration": 15, "user": "bob",
         "videos": {"large": {"url": "", "width": 0, "height": 0}, "medium": {"url": "https://cdn.pixabay.test/21-m.mp4", "width": 1280, "height": 720}}},
    ]}


def yt_search_json(ids):
    return {"items": [{"id": {"videoId": i}} for i in ids]}


def yt_videos_json():
    def v(vid, lic, dur, title):
        return {"id": vid, "snippet": {"title": title, "channelTitle": f"chan-{vid}"}, "contentDetails": {"duration": dur},
                "status": {"license": lic}}
    return {"items": [
        v("aaa", "creativeCommon", "PT4M13S", "Quantum chip explained"),
        v("bbb", "youtube", "PT3M", "Filter leaked a standard-license video"),
        v("ccc", "creativeCommon", "PT2H1M", "Far too long"),
        v("ddd", "creativeCommon", "PT45S", "Qubit count record, short"),
        v("eee", "creativeCommon", "PT3M", "Humans are returning to the moon"),
    ]}


def router(*, article_status=200, pexels_status=200, seen: list | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        url = str(request.url)
        host = request.url.host
        if host == "example.com":
            return httpx.Response(article_status, text=ARTICLE_HTML)
        if host == "www.googleapis.com" and request.url.path.endswith("/search"):
            return httpx.Response(200, json=yt_search_json(["aaa", "bbb", "ccc", "ddd", "eee"]))
        if host == "www.googleapis.com" and request.url.path.endswith("/videos"):
            return httpx.Response(200, json=yt_videos_json())
        if host == "api.pexels.com":
            return httpx.Response(pexels_status, json=pexels_json())
        if host == "pixabay.com":
            return httpx.Response(200, json=pixabay_json())
        if host.endswith(".test"):
            return httpx.Response(200, content=FILE_BYTES)
        return httpx.Response(404, text=f"unmocked {url}")
    return handler


def client(handler=None) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler or router()))


@pytest.fixture
def engine(cfg):
    e = get_engine(cfg.paths.db)
    init_db(e)
    return e


@pytest.fixture
def topic_id(engine):
    with session_scope(engine) as s:
        t = Topic(title="New quantum chip hits record qubit count", sources=[
            "https://news.ycombinator.com/item?id=1", "https://www.reddit.com/r/technology/comments/x/",
            "https://example.com/quantum"])
        s.add(t)
        s.flush()
        return t.id


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("YT_API_KEY", "yt-secret-123")
    monkeypatch.setenv("PEXELS_KEY", "px-secret-123")
    monkeypatch.setenv("PIXABAY_KEY", "pb-secret-123")


def fake_fetch_video(url, dest_root, settings):
    vid = url.rsplit("=", 1)[-1]
    folder = dest_root / vid
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{vid}.mp4"
    path.write_bytes(FILE_BYTES)
    return SourceVideo(path=path, url=url, video_id=vid, title=f"CC {vid}", creator=f"chan-{vid}",
                       license="cc-by", duration=253.0, description="a description")


# --- rules ------------------------------------------------------------------------------

def test_source_cap_depends_on_license(cfg):
    assert source_cap(cfg, "cc-by") == 10 and source_cap(cfg, "pexels") == 10
    assert source_cap(cfg, "standard") == 5
    assert source_cap(cfg, "something-new") == 3 and source_cap(cfg, None) == 3  # unrecognized means strictest


def test_render_cap_still_wins_over_a_generous_license(cfg):
    cfg.settings.render.max_source_seconds = 6
    assert source_cap(cfg, "cc-by") == 6


def test_check_pieces_per_license_and_total(cfg):
    check_pieces(cfg, [(10, "cc-by")])
    check_pieces(cfg, [(5, "standard"), (5, "pexels")])
    with pytest.raises(ThirdPartyLimit, match="'standard'.*5s"):
        check_pieces(cfg, [(8, "standard")])
    with pytest.raises(ThirdPartyLimit, match="total cap"):
        check_pieces(cfg, [(7, "pexels"), (7, "pixabay")])  # each fine, 14s together is over 12s


# --- articles ---------------------------------------------------------------------------

def test_is_article_url_skips_discussion_and_video_pages():
    assert is_article_url("https://example.com/story")
    assert is_article_url("https://en.wikipedia.org/wiki/Quantum_computing")
    for bad in ("https://www.reddit.com/r/x/comments/1/", "https://news.ycombinator.com/item?id=1",
                "https://youtu.be/abc", "https://old.reddit.com/r/x", "ftp://example.com/a", "not a url"):
        assert not is_article_url(bad), bad


def test_fetch_article_extracts_text_and_metadata():
    art = fetch_article("https://example.com/quantum", client())
    assert art.title == "Quantum chip sets record" and art.author == "Jane Doe"
    assert "two thousand qubits" in art.text and "Menu Home" not in art.text


def test_fetch_article_truncates_on_a_word_boundary():
    art = fetch_article("https://example.com/quantum", client(), max_chars=300)
    assert len(art.text) <= 304 and art.text.endswith(" ...")


@pytest.mark.parametrize("status", [403, 500])
def test_fetch_article_http_errors_become_gather_errors(status):
    with pytest.raises(GatherError, match="example.com"):
        fetch_article("https://example.com/quantum", client(router(article_status=status)))


def test_fetch_article_rejects_pages_without_article_text():
    handler = lambda req: httpx.Response(200, text="<html><body><p>Subscribe to read more.</p></body></html>")
    with pytest.raises(GatherError, match="no readable article text"):
        fetch_article("https://example.com/paywalled", client(handler))


# --- stock ------------------------------------------------------------------------------

def test_pexels_picks_a_portrait_mp4_at_most_1920_high():
    seen: list[httpx.Request] = []
    clips = search_pexels("quantum chip", "px-secret-123", client(router(seen=seen)), n=3)
    assert [c.stock_id for c in clips] == ["11"]  # id 12 is under 3s
    c = clips[0]
    assert c.file_url.endswith("11-hd.mp4") and c.creator == "Ana Lee" and c.duration == 12
    assert seen[0].headers["authorization"] == "px-secret-123" and "px-secret" not in str(seen[0].url)


def test_pixabay_falls_back_to_a_smaller_size_when_large_is_empty():
    clips = search_pixabay("quantum chip", "pb-secret-123", client(), n=3)
    assert len(clips) == 1 and clips[0].file_url.endswith("21-m.mp4") and clips[0].creator == "bob"


def test_stock_errors_never_leak_the_api_key():
    handler = lambda req: httpx.Response(401, json={})
    with pytest.raises(GatherError) as exc:
        search_pixabay("x", "pb-secret-123", client(handler))
    assert "pb-secret-123" not in str(exc.value)


def test_download_stock_writes_the_file_and_reuses_it(tmp_path):
    clip = search_pexels("q", "k", client(), 1)[0]
    calls: list[httpx.Request] = []
    c = client(router(seen=calls))
    path = download_stock(clip, tmp_path / "stock", c)
    assert path.read_bytes() == FILE_BYTES and path.name == "pexels-11.mp4"
    n = len(calls)
    assert download_stock(clip, tmp_path / "stock", c) == path and len(calls) == n  # no second download
    assert not list((tmp_path / "stock").glob("*.part"))


def test_failed_download_leaves_no_partial_file(tmp_path):
    clip = search_pexels("q", "k", client(), 1)[0]
    with pytest.raises(GatherError):
        download_stock(clip, tmp_path / "stock", client(lambda req: httpx.Response(500)))
    assert not list((tmp_path / "stock").glob("*"))


# --- Creative Commons search ---------------------------------------------------------------

def test_iso_duration():
    assert _iso_seconds("PT4M13S") == 253 and _iso_seconds("PT2H1M") == 7260 and _iso_seconds("PT45S") == 45
    assert _iso_seconds("P0D") == 0 and _iso_seconds("garbage") == 0


def test_cc_search_keeps_only_verified_cc_videos_in_relevance_order():
    seen: list[httpx.Request] = []
    hits = search_cc_videos("quantum chip", "yt-secret-123", client(router(seen=seen)), limit=5, max_minutes=20)
    assert [h.video_id for h in hits] == ["aaa", "ddd", "eee"]  # bbb is not CC, ccc is over 20 minutes
    assert hits[0].url == "https://www.youtube.com/watch?v=aaa" and hits[0].channel == "chan-aaa"
    assert all(r.headers["x-goog-api-key"] == "yt-secret-123" and "yt-secret" not in str(r.url) for r in seen)
    assert seen[0].url.params["videoLicense"] == "creativeCommon"


def test_cc_search_errors_are_gather_errors_without_the_key():
    with pytest.raises(GatherError) as exc:
        search_cc_videos("x", "yt-secret-123", client(lambda r: httpx.Response(403, json={})))
    assert "yt-secret-123" not in str(exc.value)


# --- queries and relevance ---------------------------------------------------------------

def test_topic_query_prefers_names_and_drops_headline_filler():
    q = pipeline.topic_query("OFFICIAL: NASA reveals the monumental first images from the Nancy Grace Roman Space Telescope")
    assert q == "nasa nancy grace roman space telescope"
    assert pipeline.topic_query("Tesla Ends Talks to Combine With SpaceX, Unable to Agree Terms (TSLA)") == "tesla combine spacex unable agree terms"
    assert pipeline.topic_query("a the of") == ""


def test_on_topic_needs_a_shared_significant_word():
    assert pipeline.on_topic("Roman telescope first light", "NASA reveals Roman Space Telescope images")
    assert not pipeline.on_topic("Humans are returning to the moon", "NASA reveals Roman Space Telescope images")
    assert not pipeline.on_topic("First images", "NASA reveals the first images")  # only filler in common


# --- gather_topic -----------------------------------------------------------------------

def test_gather_topic_records_every_asset_with_its_license(cfg, engine, topic_id, keys):
    report = pipeline.gather_topic(cfg, engine, topic_id, client=client(), fetch_video_fn=fake_fetch_video)
    by_kind = {a.kind: a for a in report.assets}
    assert sorted(a.kind for a in report.assets) == ["article", "stock", "stock", "video"]
    assert by_kind["article"].license == "reference" and by_kind["article"].creator == "Jane Doe"
    assert by_kind["video"].license == "cc-by" and by_kind["video"].creator == "chan-aaa"
    stock = [a for a in report.assets if a.kind == "stock"]
    assert {a.license for a in stock} == {"pexels", "pixabay"} and {a.creator for a in stock} == {"Ana Lee", "bob"}
    for a in report.assets:
        assert a.id and a.topic_id == topic_id and Path(a.local_path).exists()
    assert "quantum" in Path(by_kind["article"].local_path).read_text().lower()
    assert report.query == "quantum chip qubit count"  # stopwords and headline filler dropped, headline order
    assert len(report.warnings) == 1 and "dropped 1 Creative Commons" in report.warnings[0]  # the off-topic moon video


def test_gather_topic_is_rerunnable_without_duplicates(cfg, engine, topic_id, keys):
    first = pipeline.gather_topic(cfg, engine, topic_id, client=client(), fetch_video_fn=fake_fetch_video)
    second = pipeline.gather_topic(cfg, engine, topic_id, client=client(), fetch_video_fn=fake_fetch_video)
    assert [a.id for a in first.assets] == [a.id for a in second.assets]
    with session_scope(engine) as s:
        assert len(s.exec(select(Asset)).all()) == 4


def test_missing_keys_warn_once_each_and_articles_still_work(cfg, engine, topic_id, monkeypatch):
    for k in ("YT_API_KEY", "PEXELS_KEY", "PIXABAY_KEY"):
        monkeypatch.delenv(k, raising=False)
    report = pipeline.gather_topic(cfg, engine, topic_id, client=client())
    assert [a.kind for a in report.assets] == ["article"]
    text = "\n".join(report.warnings)
    assert text.count("YT_API_KEY") == 1 and text.count("PEXELS_KEY") == 1 and text.count("PIXABAY_KEY") == 1


def test_one_failing_source_does_not_stop_the_others(cfg, engine, topic_id, keys):
    report = pipeline.gather_topic(
        cfg, engine, topic_id, client=client(router(article_status=500, pexels_status=429)), fetch_video_fn=fake_fetch_video,
    )
    kinds = sorted(a.kind for a in report.assets)
    assert kinds == ["stock", "video"] and {a.license for a in report.assets if a.kind == "stock"} == {"pixabay"}
    text = "\n".join(report.warnings)
    assert "example.com" in text and "pexels" in text and "no article could be read" in text
    assert "px-secret-123" not in text


def test_a_failed_video_download_is_a_warning(cfg, engine, topic_id, keys):
    def boom(url, dest_root, settings):
        raise RuntimeError("yt-dlp could not fetch it")

    report = pipeline.gather_topic(cfg, engine, topic_id, client=client(), fetch_video_fn=boom, articles=False, stock=False)
    assert report.assets == [] and any("yt-dlp could not fetch it" in w for w in report.warnings)


def test_off_topic_cc_videos_are_dropped_with_a_warning(cfg, engine, topic_id, keys):
    report = pipeline.gather_topic(cfg, engine, topic_id, client=client(), fetch_video_fn=fake_fetch_video,
                                   articles=False, stock=False)
    cc = [a for a in report.assets if a.kind == "video"]
    assert [a.title for a in cc] == ["CC aaa"]  # only cc_download=1 is fetched, and it is on topic
    assert any("dropped 1 Creative Commons" in w and "no word" in w for w in report.warnings)


def test_gather_topic_flags_switch_sources_off(cfg, engine, topic_id, keys):
    calls: list[httpx.Request] = []
    report = pipeline.gather_topic(cfg, engine, topic_id, client=client(router(seen=calls)), articles=False, video=False, stock=True)
    assert {a.kind for a in report.assets} == {"stock"}
    assert not any(r.url.host in ("example.com", "www.googleapis.com") for r in calls)


def test_gather_unknown_topic(cfg, engine):
    with pytest.raises(KeyError, match="no Topic with id 99"):
        pipeline.gather_topic(cfg, engine, 99, client=client())


# --- cap enforcement ----------------------------------------------------------------------

def make_asset_and_plan(cfg, engine, fixture_video, license_code: str, start=2.0, end=10.0):
    with session_scope(engine) as s:
        t = Topic(title="cap test")
        s.add(t)
        s.flush()
        a = Asset(topic_id=t.id, kind="video", license=license_code, creator="Someone", title="Cap",
                  local_path=str(fixture_video), duration=30)
        s.add(a)
        s.flush()
        p = ClipPlan(topic_id=t.id, hook="Hook here.", script="A short original take.", title="Cap title",
                     segments=[Segment(asset_id=a.id, start=start, end=end).model_dump()])
        s.add(p)
        s.flush()
        return a.id, p.id


def test_render_refuses_a_window_over_the_license_cap(cfg, engine, fixture_video):
    _, plan_id = make_asset_and_plan(cfg, engine, fixture_video, "standard", 2.0, 10.0)  # 8s of standard-license footage
    with pytest.raises(ThirdPartyLimit, match="'standard'.*5s"):
        pipeline.render_plan(cfg, engine, plan_id, synth=fake_synth, out_dir=cfg.paths.out / "t")


def test_render_allows_the_same_window_under_a_cc_license(cfg, engine, fixture_video):
    _, plan_id = make_asset_and_plan(cfg, engine, fixture_video, "cc-by", 2.0, 10.0)
    clip, _ = pipeline.render_plan(cfg, engine, plan_id, synth=fake_synth, out_dir=cfg.paths.out / "t")
    assert Path(clip.path).exists()


def test_voiceover_cannot_borrow_past_the_license_cap(cfg, fixture_video):
    from clipper.edit.compose import RenderSpec, render_clip

    spec = RenderSpec(video=fixture_video, start=2, end=7, script="word " * 40, hook="Hook.", title="t",
                      credit="Source: X on YouTube", source_cap=5)
    result = render_clip(spec, cfg, cfg.paths.out / "cap.mp4", cfg.paths.work / "cap", synth=fake_synth)
    assert result.source_seconds <= 5 + 0.05
    assert any("held the last frame" in w for w in result.warnings)


def test_candidate_windows_are_trimmed_to_the_cap_before_the_writer_sees_them(cfg):
    from clipper.analyze.candidates import Candidate

    asset = Asset(kind="video", license="standard")
    cands = [Candidate(id=1, start=10, end=19, score=1, text="x"), Candidate(id=2, start=3, end=7, score=0.5, text="y")]
    out = pipeline.usable_candidates(cfg, asset, cands)
    assert [(c.start, c.end) for c in out] == [(10, 15), (3, 7)]
    assert cands[0].end == 19  # the originals are untouched


# --- CLI ------------------------------------------------------------------------------------

def test_cli_topics_and_gather(cfg, engine, topic_id, keys, monkeypatch):
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    config_mod.get_config.cache_clear()
    monkeypatch.setattr(pipeline, "make_client", lambda timeout: client())
    monkeypatch.setattr(pipeline, "fetch_video", fake_fetch_video)
    runner = CliRunner()
    try:
        listing = runner.invoke(app, ["topics"])
        assert listing.exit_code == 0 and "quantum chip" in listing.output.lower() and str(topic_id) in listing.output

        result = runner.invoke(app, ["gather", "--topic", str(topic_id)])
        assert result.exit_code == 0, result.output
        for needle in ("article", "stock", "video", "pexels", "pixabay", "cc-by", "reference"):
            assert needle in result.output
        missing = runner.invoke(app, ["gather", "--topic", "999"])
        assert missing.exit_code == 1 and "no Topic with id 999" in missing.output
    finally:
        config_mod.get_config.cache_clear()
