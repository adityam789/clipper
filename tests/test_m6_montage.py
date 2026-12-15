"""M6: montage and text-plus-stock modes. Offline: scripted LLM, fake TTS, synthetic footage."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest
from sqlmodel import select
from typer.testing import CliRunner

from clipper import config as config_mod
from clipper import pipeline
from clipper.analyze.scenes import Scene
from clipper.cli import app
from clipper.db import get_engine, init_db, session_scope
from clipper.edit import montage as montage_mod
from clipper.edit.captions import Card, build_ass
from clipper.edit.montage import MontageSpec, ShotSpec, beat_starts, cut_times, render_montage, sentences
from clipper.gather.license import montage_credit
from clipper.gather.rules import ThirdPartyLimit, check_pieces
from clipper.media import probe
from clipper.models import Asset, Clip, ClipPlan, Topic
from clipper.voice import WordTiming
from clipper.write.montage import assign_shots, check_montage, make_montage_plan, window_starts, MontageDraft, Shot
from clipper.write.planner import PlanError, SensitiveTopicError
from tests.helpers import fake_synth
from tests.test_m3_write import scripted_llm

ARTICLE = (
    "Researchers said on Tuesday that the new quantum chip packs two thousand qubits into a device the size "
    "of a coin, a record for the field and a step toward practical machines. The team spent six years building it."
)

GOOD = {
    "reason": "the coin-sized qubit count is the concrete claim",
    "shots": [
        {"say": "A coin sized chip holds two thousand qubits.", "text": "2,000 QUBITS"},
        {"say": "That beats every earlier record.", "text": "NEW RECORD"},
        {"say": "Would you trust it?", "text": "TRUST IT?"},
    ],
    "title": "A coin sized quantum chip",
    "description": "A new chip sets a qubit record.",
    "hashtags": ["#quantum", "science"],
    "sensitive": False,
    "sensitive_reason": "",
}


@pytest.fixture(scope="session")
def stock_video(tmp_path_factory) -> Path:
    """12s portrait clip with no audio, like most stock footage."""
    out = tmp_path_factory.mktemp("stock") / "stock.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         "testsrc2=size=720x1280:rate=30:duration=12", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(out)],
        check=True,
    )
    return out


@pytest.fixture
def engine(cfg):
    e = get_engine(cfg.paths.db)
    init_db(e)
    return e


def add_asset(engine, topic_id, kind, license_code, path, *, creator="Someone", title=None, duration=None):
    with session_scope(engine) as s:
        a = Asset(topic_id=topic_id, kind=kind, license=license_code, creator=creator, title=title or f"{kind} {license_code}",
                  local_path=str(path), duration=duration if duration is not None else probe(path).duration)
        s.add(a)
        s.flush()
        return a.id


@pytest.fixture
def topic(engine):
    with session_scope(engine) as s:
        t = Topic(title="New quantum chip hits record qubit count")
        s.add(t)
        s.flush()
        return t.id


@pytest.fixture
def article_asset(engine, topic, cfg):
    path = cfg.paths.raw / f"topic-{topic}" / "articles" / "article-1.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"Quantum chip sets record\nhttps://example.com/q\n\n{ARTICLE}\n")
    return add_asset(engine, topic, "article", "reference", path, creator="Jane Doe", title="Quantum chip sets record", duration=0)


def words(text: str, step=0.35) -> list[WordTiming]:
    return [WordTiming(text=w, start=i * step, end=(i + 1) * step - 0.03) for i, w in enumerate(text.split())]


# --- beats and cuts -------------------------------------------------------------------------

def test_sentences_split_on_terminal_punctuation():
    assert sentences("One here. Two there? Three!  Four") == ["One here.", "Two there?", "Three!", "Four"]
    assert sentences("   ") == []


def test_beat_starts_follow_sentence_ends_in_the_timed_words():
    text = "A coin sized chip. Beats every record. Trust it?"
    starts = beat_starts(words(text), sentences(text))
    assert starts == pytest.approx([0.0, 4 * 0.35, 7 * 0.35])


def test_beat_starts_fall_back_to_word_share_when_the_timed_words_lack_punctuation():
    text = "A coin sized chip. Beats every record. Trust it?"
    bare = [w.model_copy(update={"text": w.text.strip(".?")}) for w in words(text)]  # a TTS that drops punctuation
    starts = beat_starts(bare, sentences(text))
    assert len(starts) == 3 and starts[0] == 0 and starts == sorted(starts)
    assert starts[1] == pytest.approx(4 * 0.35, abs=0.36)  # near the true boundary, by word share
    with pytest.raises(ValueError):
        beat_starts([], ["x."])


def test_cut_times_lead_the_voice_and_keep_shots_a_minimum_length(cfg):
    cuts = cut_times([0.0, 2.0, 2.3], total=6.0, cfg=cfg, voice_delay=0.25)
    assert cuts[0] == 0 and cuts[-1] == 6.0 and cuts[1] == pytest.approx(2.0 + 0.25 - 0.08)
    assert all(b - a >= cfg.settings.montage.min_shot_s - 1e-9 for a, b in zip(cuts, cuts[1:]))  # 2.3 was pushed back
    with pytest.raises(ValueError, match="too short"):
        cut_times([0.0, 1.0, 5.8], total=6.0, cfg=cfg, voice_delay=0.25)


# --- captions: cards ----------------------------------------------------------------------------

def test_cards_become_animated_ass_events(cfg):
    style = cfg.style("bold-yellow")
    ass = build_ass(words("hello there"), style, total_duration=5, cards=[
        Card(text="2,000 qubits", start=0.1, end=2.0), Card(text="too short", start=3.0, end=3.1), Card(text=" ", start=1, end=2)])
    cards = [l for l in ass.splitlines() if ",Card," in l]
    assert len(cards) == 1 and "2,000 QUBITS" in cards[0] and "\\fad(" in cards[0] and "\\t(" in cards[0]
    assert "Style: Card," in ass


def test_montage_credit_lists_each_creator_once():
    line = montage_credit([("pexels", "Ana Lee", None), ("cc-by", "NASA", None), ("pexels", "Ana Lee", None), ("pixabay", None, "Clip 4")])
    assert line == "Footage: Ana Lee (Pexels) · NASA (CC BY) · Clip 4 (Pixabay)"


# --- budgets and assignment -----------------------------------------------------------------

def test_check_pieces_adds_up_shots_from_the_same_asset(cfg):
    check_pieces(cfg, [(4, "cc-by", 1), (4, "cc-by", 2)])  # two different assets: 4s each
    with pytest.raises(ThirdPartyLimit, match="one 'cc-by' asset"):
        check_pieces(cfg, [(4, "cc-by", 1), (4, "cc-by", 1), (4, "cc-by", 1)])  # one asset: 12s > 10s


def test_window_starts_prefer_steady_scenes_and_never_overlap():
    scenes = [Scene(start=0, end=2), Scene(start=2, end=12), Scene(start=12, end=15)]
    starts = window_starts(scenes, 15, need=3, n=3)
    assert starts[0] == pytest.approx(2.2)  # the longest scene first, just past its cut
    assert all(abs(a - b) >= 3 for i, a in enumerate(starts) for b in starts[i + 1:])
    assert window_starts([], 2.0, need=3, n=2) == [0.0]  # footage shorter than the window


def test_window_starts_skip_the_intro_and_end_card_of_long_videos():
    scenes = [Scene(start=0, end=20), Scene(start=20, end=100), Scene(start=100, end=128)]
    starts = window_starts(scenes, 128, need=3, n=6)
    assert min(starts) >= 3.0 and max(starts) + 3 <= 128 - 10  # nothing from the first 3s or the last 10s
    assert window_starts([Scene(start=0, end=12)], 12, need=3, n=1) == [0.0]  # short stock clips are used whole


def test_window_starts_avoid_blocked_ranges_even_in_the_fallback_scan():
    scenes = [Scene(start=0, end=60), Scene(start=60, end=120)]
    starts = window_starts(scenes, 120, need=4, n=8, blocked=[(60, 120)])
    assert starts and all(t + 4 <= 60 for t in starts)


@pytest.fixture(scope="session")
def slate_video(tmp_path_factory) -> Path:
    """3s of pale text-slate-like background, then 3s of dark footage."""
    out = tmp_path_factory.mktemp("slate") / "slate.mp4"
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "color=c=0xF2EEE4:size=320x240:rate=15:duration=3",
         "-f", "lavfi", "-i", "color=c=0x203040:size=320x240:rate=15:duration=3", "-filter_complex", "[0][1]concat=n=2:v=1:a=0",
         "-pix_fmt", "yuv420p", str(out)],
        check=True,
    )
    return out


def test_slate_detection_flags_pale_scenes_only(slate_video, tmp_path):
    from clipper.analyze.frames import bright_fraction, slate_ranges

    assert bright_fraction(slate_video, 1.0) > 0.9 and bright_fraction(slate_video, 4.5) < 0.1
    cache = tmp_path / "slates.json"
    scenes = [Scene(start=0, end=3), Scene(start=3, end=6)]
    assert slate_ranges(slate_video, scenes, cache=cache) == [(0, 3)]
    assert slate_ranges(Path("/nonexistent.mp4"), scenes, cache=cache) == [(0, 3)]  # served from the cache


def asset(id_, kind, license_code, duration):
    return Asset(id=id_, kind=kind, license=license_code, duration=duration, local_path="x")


def test_assign_shots_leads_with_licensed_video_and_respects_caps(cfg):
    footage = [asset(2, "stock", "pexels", 12), asset(1, "video", "cc-by", 30)]
    segs = assign_shots(cfg, footage, [3.0, 3.0, 3.0, 3.0], {})
    assert [s.asset_id for s in segs] == [1, 2, 1, 2]  # video first, then round robin
    per_asset: dict[int, float] = {}
    for s in segs:
        per_asset[s.asset_id] = per_asset.get(s.asset_id, 0) + (s.end - s.start)
    assert all(v <= 10 + 1e-6 for v in per_asset.values())


def test_assign_shots_scales_shots_down_together_when_one_license_allowance_is_short(cfg):
    segs = assign_shots(cfg, [asset(1, "video", "standard", 30)], [3.0, 3.0], {})  # standard allows 5s in total
    assert [round(s.end - s.start, 2) for s in segs] == [2.5, 2.5]


def test_assign_shots_errors_are_actionable(cfg):
    with pytest.raises(PlanError, match="under half a second"):
        assign_shots(cfg, [asset(1, "video", "standard", 30)], [3.0] * 12, {})
    with pytest.raises(PlanError, match="no usable footage"):
        assign_shots(cfg, [asset(1, "video", "cc-by", 0.3)], [3.0], {})
    with pytest.raises(PlanError, match="no footage"):
        assign_shots(cfg, [], [3.0], {})


# --- the writer -----------------------------------------------------------------------------------

SOURCE = f"New quantum chip hits record qubit count {ARTICLE}"


def draft(**over) -> MontageDraft:
    return MontageDraft.model_validate({**GOOD, **over})


def test_a_good_draft_passes(cfg):
    assert check_montage(draft(), SOURCE, cfg, 5) == []


@pytest.mark.parametrize("shots,needle", [
    ([{"say": "Only one beat here ok.", "text": ""}], "between 3 and 5"),
    ([{"say": "Two sentences. In one beat.", "text": ""}, {"say": "Fine.", "text": ""}, {"say": "Also fine.", "text": ""}], "exactly one sentence"),
    ([{"say": "No ending punctuation", "text": ""}, {"say": "Ok here.", "text": ""}, {"say": "Ok too.", "text": ""}], "exactly one sentence"),
    ([{"say": "A coin sized chip holds two thousand qubits.", "text": "x" * 40}] + GOOD["shots"][1:], "card text"),
    ([{"say": "Short one.", "text": ""}] * 3, "at least"),
    ([{"say": "A very long sentence " + "word " * 25 + "ends here.", "text": ""}] + GOOD["shots"][1:], "cut it to at most"),
    ([{"say": "Researchers said on Tuesday that the new quantum chip packs it.", "text": ""}] + GOOD["shots"][1:], "copied"),
    ([{"say": "A coin sized chip holds 9000 qubits.", "text": ""}] + GOOD["shots"][1:], "do not appear"),
])
def test_bad_drafts_get_specific_feedback(cfg, shots, needle):
    problems = check_montage(draft(shots=shots), SOURCE, cfg, 5)
    assert any(needle in p for p in problems), problems


def footage_assets():
    return [asset(1, "video", "cc-by", 30), asset(2, "stock", "pexels", 12)]


def run_plan(cfg, llm, **kw):
    args = dict(topic_title="New quantum chip hits record qubit count", reading=[("Quantum chip sets record", ARTICLE)],
                footage=footage_assets(), scenes={}, llm=llm, cfg=cfg, mode="montage", topic_id=1)
    return make_montage_plan(**{**args, **kw})


def test_make_montage_plan_builds_a_clipplan_with_one_segment_per_beat(cfg):
    plan = run_plan(cfg, scripted_llm(GOOD))
    assert plan.mode == "montage" and plan.hook == "A coin sized chip holds two thousand qubits."
    assert sentences(plan.hook + " " + plan.script) == [s["say"] for s in GOOD["shots"]]
    assert len(plan.segments) == 3 and plan.on_screen_text == ["2,000 QUBITS", "NEW RECORD", "TRUST IT?"]
    assert plan.hashtags == ["#quantum", "#science"]
    assert {s["asset_id"] for s in plan.segments} == {1, 2}


def test_make_montage_plan_retries_with_the_problems(cfg):
    bad = {**GOOD, "shots": GOOD["shots"][:1]}
    llm = scripted_llm(bad, GOOD)
    plan = run_plan(cfg, llm)
    assert plan.title == "A coin sized quantum chip" and len(llm.seen) == 2
    assert "between 3 and" in llm.seen[1][1] and "rejected" in llm.seen[1][1]


def test_make_montage_plan_gives_up_after_max_attempts(cfg):
    llm = scripted_llm(*[{**GOOD, "shots": GOOD["shots"][:1]}] * cfg.settings.llm.max_attempts)
    with pytest.raises(PlanError, match="no valid montage plan"):
        run_plan(cfg, llm)


def test_sensitive_topics_are_skipped_by_keyword_and_by_the_model(cfg):
    with pytest.raises(SensitiveTopicError, match="tragedy keyword .shooting."):
        run_plan(cfg, scripted_llm(GOOD), topic_title="Mass shooting suspect named")
    with pytest.raises(SensitiveTopicError, match="medical"):
        run_plan(cfg, scripted_llm({**GOOD, "sensitive": True, "sensitive_reason": "medical advice"}))
    assert run_plan(cfg, scripted_llm({**GOOD, "sensitive": True}), allow_sensitive=True).title


# --- rendering (real ffmpeg, fake TTS) ----------------------------------------------------------

def shots_for(fixture_video, stock_video, license_a="cc-by", license_b="pexels"):
    return [
        ShotSpec(video=fixture_video, start=2.0, asset_id=1, license=license_a, creator="Test Lab", title="CC"),
        ShotSpec(video=stock_video, start=0.0, asset_id=2, license=license_b, creator="Ana Lee", title="Stock"),
        ShotSpec(video=fixture_video, start=14.0, asset_id=1, license=license_a, creator="Test Lab", title="CC"),
    ]


def spec_for(fixture_video, stock_video, **over):
    base = dict(shots=shots_for(fixture_video, stock_video), hook=GOOD["shots"][0]["say"],
                script=" ".join(s["say"] for s in GOOD["shots"][1:]), on_screen_text=[s["text"] for s in GOOD["shots"]],
                title="A coin sized quantum chip")
    return MontageSpec(**{**base, **over})


def test_render_montage_cuts_to_the_beats(cfg, fixture_video, stock_video, tmp_path):
    out = tmp_path / "m.mp4"
    result = render_montage(spec_for(fixture_video, stock_video, style_id="clean-cyan"), cfg, out, tmp_path / "w", synth=fake_synth)
    info = probe(out)
    assert (info.width, info.height, info.audio_codec, info.video_codec) == (1080, 1920, "aac", "h264")
    assert info.duration == pytest.approx(result.duration) and result.duration == pytest.approx(0.25 + 17 * 0.35 + 0.5, abs=0.25)
    side = json.loads(out.with_suffix(".json").read_text())
    cuts = side["cuts"]
    assert len(cuts) == 4 and cuts[0] == 0 and all(b > a for a, b in zip(cuts, cuts[1:]))
    assert cuts[1] == pytest.approx(0.25 + 8 * 0.35 - 0.08, abs=0.01)  # lands just before beat 2 is spoken
    assert side["credit"] == "Footage: Test Lab (CC BY) · Ana Lee (Pexels)"
    ass = (tmp_path / "w" / "captions.ass").read_text()
    assert "2,000 qubits" in ass.lower() and ass.count(",Card,") == 3 and "Footage: Test Lab (CC BY)" in ass
    assert result.source_seconds <= 10 + 4 + 1e-6 and result.style_id == "clean-cyan"


def capture_ffmpeg(monkeypatch):
    calls = []
    monkeypatch.setattr(montage_mod, "run_ffmpeg", lambda args, cwd=None: calls.append(args))
    monkeypatch.setattr(montage_mod, "probe", lambda p: type("I", (), {"duration": 30.0, "has_video": True, "has_audio": True, "width": 1280, "height": 720})()
                        if str(p).endswith("cc.mp4") else type("I", (), {"duration": 12.0, "has_video": True, "has_audio": False, "width": 720, "height": 1280})())
    return calls


def graph_of(args):
    return args[args.index("-filter_complex") + 1]


def test_montage_ducks_source_audio_and_text_stock_drops_it(cfg, fixture_video, stock_video, tmp_path, monkeypatch):
    calls = capture_ffmpeg(monkeypatch)
    for mode in ("montage", "text_stock"):
        spec = spec_for(fixture_video, stock_video, mode=mode)
        render_montage(spec, cfg, tmp_path / f"{mode}.mp4", tmp_path / mode, synth=fake_synth)
    montage_graph, text_graph = graph_of(calls[0]), graph_of(calls[1])
    assert "amix" in montage_graph and f"volume={cfg.settings.render.source_audio_level}" in montage_graph
    assert "anullsrc" in montage_graph  # the silent stock shot is padded so the audio stays in sync
    assert "amix" not in text_graph and "concat=n=3:v=0:a=1" not in text_graph  # the narration is the whole soundtrack
    assert "concat=n=3:v=1:a=0" in text_graph


def test_text_stock_cards_are_bigger_than_montage_cards(cfg, fixture_video, stock_video, tmp_path):
    for mode in ("montage", "text_stock"):
        render_montage(spec_for(fixture_video, stock_video, mode=mode), cfg, tmp_path / f"{mode}.mp4", tmp_path / mode, synth=fake_synth)
    size = lambda m: int(next(l for l in (tmp_path / m / "captions.ass").read_text().splitlines() if l.startswith("Style: Card")).split(",")[2])
    assert size("text_stock") > size("montage")


def test_license_cap_trims_shots_and_holds_the_last_frame(cfg, fixture_video, stock_video, tmp_path):
    cfg.settings.gather.seconds_by_license["standard"] = 2.0
    shots = shots_for(fixture_video, stock_video, license_a="standard")  # shots 1 and 3 share one 2s allowance
    result = render_montage(spec_for(fixture_video, stock_video, shots=shots), cfg, tmp_path / "t.mp4", tmp_path / "w", synth=fake_synth)
    assert any("holds its last frame" in w for w in result.warnings)
    assert result.source_seconds < 2.0 + probe(stock_video).duration  # never more than the caps allow
    side = json.loads((tmp_path / "t.json").read_text())
    assert side["result"]["source_seconds"] == pytest.approx(result.source_seconds)


def test_the_total_cap_can_leave_a_shot_with_nothing(cfg, fixture_video, stock_video, tmp_path):
    cfg.settings.gather.max_total_source_s = 0.3
    with pytest.raises(ThirdPartyLimit, match="shot 1 would get only"):
        render_montage(spec_for(fixture_video, stock_video), cfg, tmp_path / "t.mp4", tmp_path / "w", synth=fake_synth)
    assert not (tmp_path / "t.mp4").exists()


def test_shot_and_sentence_counts_must_match(cfg, fixture_video, stock_video, tmp_path):
    spec = spec_for(fixture_video, stock_video, script="Only one more sentence here.")
    with pytest.raises(ValueError, match="2 sentence.*3 shot"):
        render_montage(spec, cfg, tmp_path / "t.mp4", tmp_path / "w", synth=fake_synth)
    with pytest.raises(ValueError, match="starts at 99"):
        bad = spec_for(fixture_video, stock_video)
        bad.shots[0].start = 99
        render_montage(bad, cfg, tmp_path / "t.mp4", tmp_path / "w", synth=fake_synth)


# --- pipeline: plan_topic and render_plan ---------------------------------------------------------

def test_plan_topic_auto_picks_montage_when_licensed_video_exists(cfg, engine, topic, article_asset, fixture_video, stock_video):
    cc = add_asset(engine, topic, "video", "cc-by", fixture_video, creator="Test Lab")
    st = add_asset(engine, topic, "stock", "pexels", stock_video, creator="Ana Lee")
    llm = scripted_llm(GOOD)
    plan = pipeline.plan_topic(cfg, engine, topic, llm)
    assert plan.id and plan.mode == "montage" and {s["asset_id"] for s in plan.segments} == {cc, st}
    assert "coin" in llm.seen[0][1] and "Quantum chip sets record" in llm.seen[0][1]  # the article is the reading material


def test_plan_topic_text_stock_uses_only_stock(cfg, engine, topic, article_asset, fixture_video, stock_video):
    add_asset(engine, topic, "video", "cc-by", fixture_video)
    st = add_asset(engine, topic, "stock", "pexels", stock_video)
    plan = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="text_stock")
    assert plan.mode == "text_stock" and {s["asset_id"] for s in plan.segments} == {st}
    assert all(s["end"] - s["start"] <= 10 for s in plan.segments)
    auto = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD))  # video exists, so auto means montage
    assert auto.mode == "montage"


def test_auto_falls_back_to_text_stock_without_licensed_video(cfg, engine, topic, article_asset, fixture_video, stock_video):
    add_asset(engine, topic, "video", "standard", fixture_video)
    add_asset(engine, topic, "stock", "pixabay", stock_video)
    assert pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD)).mode == "text_stock"


def test_no_safe_footage_is_a_clear_error(cfg, engine, topic, article_asset, fixture_video):
    with pytest.raises(PlanError, match="no safely licensed footage.*PEXELS_KEY"):
        pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD))
    add_asset(engine, topic, "video", "standard", fixture_video)
    with pytest.raises(PlanError, match="--include-standard"):
        pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD))
    plan = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), include_standard=True)
    assert plan.mode == "montage" and sum(s["end"] - s["start"] for s in plan.segments) <= 5 + 1e-6  # the standard cap


def test_plan_topic_input_errors(cfg, engine, topic):
    with pytest.raises(ValueError, match="mode must be"):
        pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), mode="remix")
    with pytest.raises(KeyError, match="no Topic"):
        pipeline.plan_topic(cfg, engine, 999, scripted_llm(GOOD))
    with pytest.raises(PlanError, match="no assets yet"):
        pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD))


def test_render_plan_dispatches_multi_shot_plans(cfg, engine, topic, article_asset, fixture_video, stock_video, monkeypatch):
    add_asset(engine, topic, "video", "cc-by", fixture_video, creator="Test Lab")
    add_asset(engine, topic, "stock", "pexels", stock_video, creator="Ana Lee")
    plan = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD), style_id="loud-pink")
    clip, result = pipeline.render_plan(cfg, engine, plan.id, synth=fake_synth, out_dir=cfg.paths.out / "t")
    info = probe(Path(clip.path))
    assert (info.width, info.height) == (1080, 1920) and clip.review_status == "pending"  # still needs a human (guard 6)
    assert result.style_id == "loud-pink"
    with session_scope(engine) as s:
        assert s.exec(select(Clip)).one().plan_id == plan.id


def test_render_plan_reports_an_edited_plan_that_no_longer_matches(cfg, engine, topic, article_asset, fixture_video, stock_video):
    add_asset(engine, topic, "video", "cc-by", fixture_video)
    add_asset(engine, topic, "stock", "pexels", stock_video)
    plan = pipeline.plan_topic(cfg, engine, topic, scripted_llm(GOOD))
    with session_scope(engine) as s:
        s.get(ClipPlan, plan.id).script = "Just one more beat."  # a reviewer trimmed the script
    with pytest.raises(ValueError, match="each shot covers one sentence"):
        pipeline.render_plan(cfg, engine, plan.id, synth=fake_synth, out_dir=cfg.paths.out / "t")


# --- CLI --------------------------------------------------------------------------------------------

def test_cli_plan_and_render(cfg, engine, topic, article_asset, fixture_video, stock_video, monkeypatch):
    add_asset(engine, topic, "video", "cc-by", fixture_video, creator="Test Lab")
    add_asset(engine, topic, "stock", "pexels", stock_video, creator="Ana Lee")
    monkeypatch.setenv("CLIPPER_HOME", str(cfg.paths.root))
    config_mod.get_config.cache_clear()
    monkeypatch.setattr("clipper.write.llm.make_llm", lambda settings: scripted_llm(GOOD, GOOD))
    monkeypatch.setattr(montage_mod, "get_synthesizer", lambda provider: fake_synth)
    runner = CliRunner()
    try:
        result = runner.invoke(app, ["plan", "--topic", str(topic), "--mode", "text-stock"])
        assert result.exit_code == 0, result.output
        assert "text_stock" in result.output and "A coin sized chip holds two thousand qubits." in result.output and "clipper render --plan-id" in result.output
        rendered = runner.invoke(app, ["plan", "--topic", str(topic), "--render"])
        assert rendered.exit_code == 0, rendered.output
        assert "review_status=pending" in rendered.output and ".mp4" in rendered.output
        missing = runner.invoke(app, ["plan", "--topic", "999"])
        assert missing.exit_code == 1 and "no Topic" in missing.output
    finally:
        config_mod.get_config.cache_clear()
