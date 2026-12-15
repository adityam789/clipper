"""M7: originality guards. Style rotation, script similarity, sensitive topics, daily cap. Offline."""

from __future__ import annotations

from datetime import timedelta

import pytest
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper import guards, pipeline
from clipper.cli import app
from clipper.db import session_scope
from clipper.models import Clip, ClipPlan, utcnow
from clipper.trends.score import blocked_by
from clipper.write.montage import check_montage, MontageDraft
from clipper.write.planner import PlanError, SensitiveTopicError
from clipper.write.similarity import most_similar, same_opening, similarity, similarity_problem
from tests.test_m3_write import scripted_llm
from tests.test_m6_montage import (  # noqa: F401  (fixtures)
    ARTICLE, GOOD, add_asset, article_asset, engine, run_plan, stock_video, topic,
)

OTHER = {
    **GOOD,
    "shots": [
        {"say": "Two thousand qubits now fit on a coin.", "text": "COIN SIZED"},
        {"say": "Older machines filled whole rooms.", "text": "ROOMS TO COINS"},
        {"say": "What would you build first?", "text": "BUILD WHAT?"},
    ],
}
VOICEOVER = " ".join(s["say"] for s in GOOD["shots"])


def add_plan(engine, *, style=None, text="some script about space", clip="pending", age_h=0.0):
    with session_scope(engine) as s:
        p = ClipPlan(hook=text, script="", title="t", style_id=style)
        s.add(p)
        s.flush()
        if clip:
            s.add(Clip(plan_id=p.id, path="x.mp4", duration=8, review_status=clip, created_at=utcnow() - timedelta(hours=age_h)))
        return p.id


# --- similarity (guard 5) ---------------------------------------------------------------------

def test_similarity_is_high_for_the_same_script_and_low_for_different_topics():
    a = "A coin sized chip holds two thousand qubits. That beats every earlier record."
    b = "Rain forests lose a football pitch of trees every few seconds. Who pays for that?"
    assert similarity(a, a) == pytest.approx(1.0)
    assert similarity(a, b) < 0.1
    assert similarity("", a) == 0.0
    assert most_similar(a, []) == (0.0, None)
    score, hit = most_similar(a, [b, a])
    assert score == pytest.approx(1.0) and hit == a


def test_similarity_ignores_stopwords_and_case():
    assert similarity("The chip is a record", "THE CHIP IS THE RECORD") == pytest.approx(1.0)


def test_same_opening_matches_first_words_only():
    old = ["Did you know this chip is tiny?", "Rockets are loud."]
    assert same_opening("Did you know the moon is far?", old, 3) == old[0]
    assert same_opening("Did you see that?", old, 3) is None
    assert same_opening("Two words", old, 3) is None and same_opening("Anything", old, 0) is None


def test_similarity_problem_messages():
    assert similarity_problem("x y z", [], 0.5, 3, 10) is None
    msg = similarity_problem(VOICEOVER, [VOICEOVER], 0.5, 3, 10)
    assert "too similar" in msg and "different angle" in msg
    msg = similarity_problem("Did you know about cats?", ["Did you know about quantum chips and coins?"], 0.9, 3, 10)
    assert "same 3 words" in msg
    assert similarity_problem("Did you know about cats?", ["Did you know about quantum chips and coins?"], 0.9, 3, 0) is None


def test_the_writer_is_sent_back_when_a_script_repeats_a_recent_clip(cfg):
    llm = scripted_llm(GOOD, OTHER)
    plan = run_plan(cfg, llm, history=[VOICEOVER])
    assert plan.hook == OTHER["shots"][0]["say"]
    assert "too similar to a recent clip" in llm.seen[1][1]


def test_repeating_scripts_fail_the_plan_after_all_attempts(cfg):
    with pytest.raises(PlanError, match="too similar"):
        run_plan(cfg, scripted_llm(GOOD, GOOD, GOOD), history=[VOICEOVER])
    assert run_plan(cfg, scripted_llm(GOOD), history=None).title  # no history, no check


def test_check_montage_reports_similarity_with_history(cfg):
    draft = MontageDraft.model_validate(GOOD)
    assert not [p for p in check_montage(draft, ARTICLE, cfg, 5, None) if "similar" in p]
    assert [p for p in check_montage(draft, ARTICLE, cfg, 5, [VOICEOVER]) if "similar" in p]


# --- history and cap -------------------------------------------------------------------------

def test_recent_scripts_use_clips_that_were_not_rejected_newest_first(cfg, engine):
    add_plan(engine, text="first kept")
    add_plan(engine, text="rejected one", clip="rejected")
    add_plan(engine, text="never rendered", clip=None)
    add_plan(engine, text="second kept", clip="approved")
    assert guards.recent_scripts(cfg, engine) == ["second kept", "first kept"]
    cfg.settings.guards.similarity_window = 1
    assert guards.recent_scripts(cfg, engine) == ["second kept"]


def test_daily_cap_counts_the_last_24_hours_and_skips_rejected_clips(cfg, engine):
    cfg.settings.guards.daily_cap = 3
    add_plan(engine, age_h=30)  # too old to count
    add_plan(engine, clip="rejected")  # rejected clips do not count
    add_plan(engine)
    add_plan(engine, age_h=5)
    assert guards.clips_last_24h(engine) == 2
    guards.check_daily_cap(cfg, engine)  # 2 of 3: fine
    add_plan(engine)
    with pytest.raises(guards.DailyCapReached, match="3 clips in the last 24 hours"):
        guards.check_daily_cap(cfg, engine)
    cfg.settings.guards.daily_cap = 0  # 0 turns the cap off
    guards.check_daily_cap(cfg, engine)


def test_render_plan_stops_at_the_cap_before_any_work(cfg, engine):
    cfg.settings.guards.daily_cap = 1
    add_plan(engine)
    with pytest.raises(guards.DailyCapReached):
        pipeline.render_plan(cfg, engine, 1)


def test_cli_render_reports_the_cap_and_the_guards_command(cfg, engine, monkeypatch):
    cfg.settings.guards.daily_cap = 1
    add_plan(engine)
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    (cfg.paths.config / "settings.yaml").write_text(
        (cfg.paths.config / "settings.yaml").read_text().replace("daily_cap: 5", "daily_cap: 1")
    )
    config_mod.get_config.cache_clear()
    runner = CliRunner()
    try:
        out = runner.invoke(app, ["render", "--plan-id", "1"])
        assert out.exit_code == 1 and "24 hours" in out.output and "--ignore-cap" in out.output
        status = runner.invoke(app, ["guards"])
        assert status.exit_code == 0 and "1 of 1 clips" in status.output and "REACHED" in status.output
        assert "next style:" in status.output and "tragedy" in status.output
    finally:
        config_mod.get_config.cache_clear()


# --- style rotation (guard 4) ------------------------------------------------------------------

def test_pick_style_rotates_through_all_styles(cfg, engine):
    ids = [s.id for s in cfg.styles]
    seen = []
    for _ in range(len(ids) * 2):
        sid = guards.pick_style(cfg, engine)
        seen.append(sid)
        add_plan(engine, style=sid)
    assert seen[: len(ids)] == ids and seen[len(ids):] == ids  # each once, then round again


def test_pick_style_treats_unstyled_plans_as_the_first_style_and_can_be_turned_off(cfg, engine):
    ids = [s.id for s in cfg.styles]
    add_plan(engine, style=None)  # rendered with the default, the first style
    assert guards.pick_style(cfg, engine) == ids[1]
    cfg.settings.guards.rotate_styles = False
    assert guards.pick_style(cfg, engine) == ids[0]


def test_plan_topic_rotates_styles_unless_one_is_chosen(cfg, engine, topic, article_asset, stock_video):
    add_asset(engine, topic, "stock", "pexels", stock_video, creator="Ana Lee")
    first = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock")
    second = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock")
    chosen = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock", style_id="loud-pink")
    assert [first.style_id, second.style_id, chosen.style_id] == ["bold-yellow", "clean-cyan", "loud-pink"]


def test_plan_topic_checks_similarity_against_rendered_clips(cfg, engine, topic, article_asset, stock_video):
    add_asset(engine, topic, "stock", "pexels", stock_video, creator="Ana Lee")
    p = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock")
    with session_scope(engine) as s:
        s.add(Clip(plan_id=p.id, path="x.mp4", duration=8))  # now a real, unrejected clip
    with pytest.raises(PlanError, match="too similar"):
        pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD, GOOD, GOOD), mode="text_stock")
    again = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock", allow_similar=True)
    assert again.hook == p.hook


# --- sensitive topics (guard 7) ----------------------------------------------------------------

def test_find_sensitive_matches_whole_words_with_a_category(cfg):
    hit = guards.find_sensitive("Mass shooting suspect named", cfg)
    assert (hit.category, hit.phrase) == ("tragedy", "shooting")
    assert guards.find_sensitive("The death   toll rises", cfg).phrase == "death toll"  # any whitespace
    assert guards.find_sensitive("A new Vaccines study", cfg).category == "health"  # short suffix
    assert guards.find_sensitive("Investors panic as stock market falls", cfg).category == "finance"
    assert guards.find_sensitive("Judge sets verdict date", cfg).category == "legal"


def test_find_sensitive_does_not_match_inside_other_words(cfg):
    for text in ("Police investigation of the drugstore", "New chip is a hit", "Adrenaline junkies", "Meditation apps for sleep"):
        assert guards.find_sensitive(text, cfg) is None, text


def test_trend_blocklist_uses_the_same_matching(cfg):
    assert blocked_by("New vaccine trial", cfg.blocklist) == "vaccine"
    assert blocked_by("Chip day", cfg.blocklist) is None
    assert blocked_by("Drugstore opens", cfg.blocklist) is None


def test_a_flat_blocklist_in_niches_yaml_still_loads(cfg):
    path = cfg.paths.config / "niches.yaml"
    path.write_text("blocklist:\n  - Lawsuit\n  - drug\n")
    loaded = config_mod.load_config(cfg.paths.root)
    assert loaded.blocklist == ["lawsuit", "drug"] and loaded.blocklist_categories == {"other": ["lawsuit", "drug"]}


def test_a_sensitive_script_is_caught_even_when_the_topic_looked_clean(cfg):
    leak = {**GOOD, "shots": [GOOD["shots"][0], {"say": "The lawsuit changes everything.", "text": "LAWSUIT"}, GOOD["shots"][2]]}
    with pytest.raises(SensitiveTopicError, match="written script"):
        run_plan(cfg, scripted_llm(leak))
    assert run_plan(cfg, scripted_llm(leak), allow_sensitive=True).title
