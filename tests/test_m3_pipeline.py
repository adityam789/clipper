from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from sqlmodel import select
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper import pipeline
from clipper.analyze.transcribe import Transcript
from clipper.cli import app
from clipper.db import get_engine, init_db, session_scope
from clipper.gather.video import SourceTooLong, fetch_video
from clipper.media import probe
from clipper.models import Asset, Clip, ClipPlan, Topic
from tests.helpers import fake_synth
from tests.test_m3_analyze import FakeWhisper, make_transcript
from tests.test_m3_write import GOOD, scripted_llm

SPEECH = make_transcript([
    (1.0, 5.0, "intro words about nothing much at all here"),
    (14.0, 19.0, "the new chip packs two billion transistors into a space smaller than rice"),
])


@pytest.fixture
def engine(cfg):
    e = get_engine(cfg.paths.db)
    init_db(e)
    return e


def test_stages_end_to_end(cfg, engine, fixture_video, monkeypatch):
    monkeypatch.setattr(pipeline, "transcribe", lambda *a, **k: SPEECH)
    asset = pipeline.gather_local(cfg, engine, fixture_video, creator="Test Lab", license_code="cc-by", title="Chip demo")
    analysis = pipeline.analyze_asset(cfg, asset)
    assert analysis.candidates and analysis.duration == pytest.approx(30, abs=0.1)

    best = analysis.candidates[0]
    llm = scripted_llm({**GOOD, "candidate": best.id})
    plan = pipeline.plan_asset(cfg, engine, asset, analysis, llm, style_id="clean-cyan")
    assert plan.id is not None and plan.parsed_segments()[0].start == best.start

    clip, result = pipeline.render_plan(cfg, engine, plan.id, synth=fake_synth, out_dir=cfg.paths.out / "t")
    out = Path(clip.path)
    info = probe(out)
    assert (info.width, info.height) == (1080, 1920) and info.audio_codec == "aac"
    assert clip.review_status == "pending"  # nothing is publishable until a human approves (guard 6)
    assert "Source: Test Lab (CC BY)" in (cfg.paths.work / f"clip-{out.stem}" / "captions.ass").read_text()
    assert result.style_id == "clean-cyan"

    with session_scope(engine) as s:
        assert s.exec(select(Topic)).one().title == "Chip demo"
        assert s.exec(select(Asset)).one().license == "cc-by"
        assert s.exec(select(ClipPlan)).one().hook.startswith("Your next laptop")
        assert s.exec(select(Clip)).one().duration == pytest.approx(info.duration, abs=0.1)


def test_render_plan_unknown_id(cfg, engine):
    with pytest.raises(KeyError, match="no ClipPlan"):
        pipeline.render_plan(cfg, engine, 404, synth=fake_synth)


def test_analysis_is_cached_between_runs(cfg, engine, fixture_video):
    model = FakeWhisper()
    asset = pipeline.gather_local(cfg, engine, fixture_video, creator="x", license_code="local", title=None)
    pipeline.analyze_asset(cfg, asset, whisper_model=model)
    pipeline.analyze_asset(cfg, asset, whisper_model=model)
    assert model.calls == 1


# --- gather ---------------------------------------------------------------------------

class FakeYDL:
    info = {
        "id": "abc123", "title": "Chip demo", "uploader": "Test Lab", "duration": 30,
        "license": "Creative Commons Attribution license (reuse allowed)",
        "webpage_url": "https://youtu.be/abc123", "description": "A demo.",
    }
    downloads = 0
    source = None

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def extract_info(self, url, download=False):
        return dict(self.info)

    def process_ie_result(self, info, download=True):
        FakeYDL.downloads += 1
        dest = Path(self.opts["outtmpl"].replace("%(id)s", info["id"]).replace("%(ext)s", "mp4"))
        shutil.copy(FakeYDL.source, dest)


def test_fetch_video_records_license_and_reuses_download(cfg, fixture_video, monkeypatch):
    import yt_dlp

    FakeYDL.source, FakeYDL.downloads = fixture_video, 0
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    first = fetch_video("https://youtu.be/abc123", cfg.paths.raw, cfg.settings.download)
    assert first.license == "cc-by" and first.creator == "Test Lab" and first.path.exists()
    fetch_video("https://youtu.be/abc123", cfg.paths.raw, cfg.settings.download)
    assert FakeYDL.downloads == 1  # second call reused the file


def test_fetch_video_refuses_long_sources(cfg, fixture_video, monkeypatch):
    import yt_dlp

    monkeypatch.setattr(yt_dlp, "YoutubeDL", type("Long", (FakeYDL,), {"info": {**FakeYDL.info, "duration": 3 * 3600}}))
    with pytest.raises(SourceTooLong, match="limit is 20 min"):
        fetch_video("https://youtu.be/abc123", cfg.paths.raw, cfg.settings.download)


def test_gather_url_reuses_asset_row(cfg, engine, fixture_video, monkeypatch):
    import yt_dlp

    FakeYDL.source = fixture_video
    monkeypatch.setattr(yt_dlp, "YoutubeDL", FakeYDL)
    a = pipeline.gather_url(cfg, engine, "https://youtu.be/abc123")
    b = pipeline.gather_url(cfg, engine, "https://youtu.be/abc123")
    assert a.id == b.id and a.description == "A demo."
    with session_scope(engine) as s:
        assert len(s.exec(select(Asset)).all()) == 1


# --- CLI ------------------------------------------------------------------------------

@pytest.fixture
def cli_env(cfg, monkeypatch):
    """Point the CLI at the temp config root and replace network/model pieces."""
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    config_mod.get_config.cache_clear()
    monkeypatch.setattr(pipeline, "transcribe", lambda *a, **k: SPEECH)
    monkeypatch.setattr("clipper.edit.compose.get_synthesizer", lambda provider: fake_synth)
    yield cfg
    config_mod.get_config.cache_clear()


def test_cli_make_from_local_file(cli_env, fixture_video, monkeypatch):
    monkeypatch.setattr("clipper.write.llm.make_llm", lambda settings: scripted_llm(GOOD))
    result = CliRunner().invoke(app, ["make", "--video", str(fixture_video), "--credit", "Test Lab", "--license", "cc-by"])
    assert result.exit_code == 0, result.output
    assert "title: A chip smaller than rice" in result.output and "review_status=pending" in result.output
    clips = list((cli_env.paths.out).rglob("*.mp4"))
    assert len(clips) == 1 and probe(clips[0]).height == 1920


def test_cli_make_plan_only_then_render_plan_id(cli_env, fixture_video, monkeypatch):
    monkeypatch.setattr("clipper.write.llm.make_llm", lambda settings: scripted_llm(GOOD))
    runner = CliRunner()
    r1 = runner.invoke(app, ["make", "--video", str(fixture_video), "--credit", "Test Lab", "--plan-only"])
    assert r1.exit_code == 0 and "clipper render --plan-id 1" in r1.output
    assert not list(cli_env.paths.out.rglob("*.mp4"))
    r2 = runner.invoke(app, ["render", "--plan-id", "1"])
    assert r2.exit_code == 0, r2.output
    assert len(list(cli_env.paths.out.rglob("*.mp4"))) == 1


def test_cli_make_sensitive_exits_2(cli_env, fixture_video, monkeypatch):
    flagged = {**GOOD, "sensitive": True, "sensitive_reason": "legal matter"}
    monkeypatch.setattr("clipper.write.llm.make_llm", lambda settings: scripted_llm(flagged))
    r = CliRunner().invoke(app, ["make", "--video", str(fixture_video), "--credit", "x"])
    assert r.exit_code == 2 and "sensitive topic" in r.output
    assert not list(cli_env.paths.out.rglob("*.mp4"))


def test_cli_make_argument_rules(cli_env, fixture_video):
    runner = CliRunner()
    assert runner.invoke(app, ["make"]).exit_code == 1
    r = runner.invoke(app, ["make", "--video", str(fixture_video)])
    assert r.exit_code == 1 and "--credit is required" in r.output
    r = runner.invoke(app, ["make", "--url", "u", "--video", str(fixture_video), "--credit", "x"])
    assert r.exit_code == 1 and "exactly one" in r.output
    assert runner.invoke(app, ["render"]).exit_code == 1
