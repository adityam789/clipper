from __future__ import annotations

from datetime import date

import pytest
from sqlmodel import select
from typer.testing import CliRunner

from clipper import system
from clipper.cli import app
from clipper.db import get_engine, init_db, session_scope
from clipper.models import Asset, Clip, ClipPlan, Metric, Segment, Topic, Upload


def test_help_runs():
    result = CliRunner().invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "Clipper" in result.output


def test_config_loads_yaml(cfg):
    assert cfg.settings.llm.provider == "ollama"
    assert cfg.settings.render.source_audio_level == 0.15
    assert [s.id for s in cfg.styles][:2] == ["bold-yellow", "clean-cyan"]
    assert cfg.style("clean-cyan").uppercase is False
    with pytest.raises(KeyError):
        cfg.style("nope")


def test_config_defaults_without_files(tmp_path):
    from clipper.config import load_config

    cfg = load_config(tmp_path)
    assert cfg.settings.render.width == 1080 and cfg.styles[0].id == "default"


def test_all_tables_round_trip(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    init_db(engine)
    with session_scope(engine) as s:
        topic = Topic(title="Chip launch", sources=["https://example.com"])
        s.add(topic)
        s.flush()
        asset = Asset(topic_id=topic.id, kind="video", license="cc-by", duration=30.0)
        s.add(asset)
        s.flush()
        plan = ClipPlan(
            topic_id=topic.id,
            hook="Hook.",
            script="Take.",
            title="T",
            segments=[Segment(asset_id=asset.id, start=1, end=9).model_dump()],
            hashtags=["#a"],
        )
        s.add(plan)
        s.flush()
        clip = Clip(plan_id=plan.id, path="x.mp4", duration=8.0)
        s.add(clip)
        s.flush()
        upload = Upload(clip_id=clip.id, platform="youtube")
        s.add(upload)
        s.flush()
        s.add(Metric(upload_id=upload.id, day=date(2026, 12, 4), views=10))
    with session_scope(engine) as s:
        plan = s.exec(select(ClipPlan)).one()
        assert plan.parsed_segments()[0].duration == 8
        assert plan.voiceover == "Hook. Take."
        assert plan.hashtags == ["#a"]
        assert s.exec(select(Clip)).one().review_status == "pending"


def test_require_ffmpeg_missing(monkeypatch):
    monkeypatch.setattr(system.shutil, "which", lambda _: None)
    with pytest.raises(system.MissingDependency, match="brew install ffmpeg"):
        system.require_ffmpeg()


def test_require_ffmpeg_present():
    system.require_ffmpeg()  # the dev machine has it; CI must install it


def test_stale_database_gets_a_clear_error(tmp_path):
    import sqlite3

    from clipper.db import SchemaOutOfDate

    db = tmp_path / "old.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE asset (id INTEGER PRIMARY KEY, kind TEXT)")  # an older, smaller schema
    con.commit()
    con.close()
    with pytest.raises(SchemaOutOfDate, match="table 'asset' lacks"):
        init_db(get_engine(db))
