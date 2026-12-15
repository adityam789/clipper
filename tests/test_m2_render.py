from __future__ import annotations

import json
import subprocess

import pytest
from typer.testing import CliRunner

from clipper.cli import app
from clipper.edit.captions import ass_color, ass_escape, ass_time, build_ass, group_words
from clipper.edit.compose import RenderSpec, render_clip
from clipper.edit.reframe import crop_box, pick_center_x
from clipper.media import probe
from clipper.voice import VoiceResult, WordTiming, estimate_word_timings, get_synthesizer
from tests.helpers import fake_synth

SCRIPT = "Seven seconds. That is all this chip needs to beat a laptop. Wait for the second half."


def ffprobe_json(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-print_format", "json", "-show_streams", str(path)],
        capture_output=True, text=True, check=True,
    ).stdout
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


def test_render_outputs_valid_vertical_mp4(cfg, fixture_video, tmp_path):
    spec = RenderSpec(
        video=fixture_video, start=5, end=13, script=SCRIPT, title="Tiny chip, big claim",
        credit="Source: test pattern (synthetic, CC0)",
    )
    out = tmp_path / "clip.mp4"
    result = render_clip(spec, cfg, out, tmp_path / "work", synth=fake_synth)

    streams = ffprobe_json(out)
    assert streams["video"]["codec_name"] == "h264"
    assert (streams["video"]["width"], streams["video"]["height"]) == (1080, 1920)
    assert streams["video"]["pix_fmt"] == "yuv420p"
    assert streams["audio"]["codec_name"] == "aac"
    assert probe(out).duration == pytest.approx(8.0, abs=0.2)
    assert result.warnings == []
    assert out.with_suffix(".json").exists()
    ass = (tmp_path / "work" / "captions.ass").read_text()
    assert "Tiny chip, big claim" in ass and "Source: test pattern" in ass


def test_source_audio_is_ducked(cfg, fixture_video, tmp_path):
    """Window 14-18s holds the loud burst. A silent voice track exposes just the ducked source."""
    import subprocess

    def silent_synth(text, out_path, voice, rate="+0%"):
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "anullsrc=r=24000:cl=mono", "-t", "1", "-c:a", "libmp3lame", str(out_path)], check=True)
        return VoiceResult(audio_path=out_path, duration=1.0, words=[WordTiming(text="a", start=0, end=0.5)])

    def loudness(path):
        err = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128", "-f", "null", "-"],
                             capture_output=True, text=True).stderr
        return float(err.split("I:")[-1].split("LUFS")[0])

    cfg.settings.render.source_audio_level = 1.0
    full = tmp_path / "full.mp4"
    render_clip(RenderSpec(video=fixture_video, start=14, end=18, script="x"), cfg, full, tmp_path / "w1", silent_synth)
    cfg.settings.render.source_audio_level = 0.15
    ducked = tmp_path / "ducked.mp4"
    render_clip(RenderSpec(video=fixture_video, start=14, end=18, script="x"), cfg, ducked, tmp_path / "w2", silent_synth)
    # 0.15 is about -16.5 dB; allow slack for the loudnorm'd silence and fades
    assert loudness(full) - loudness(ducked) == pytest.approx(16.5, abs=3.0)


def test_long_script_extends_then_warns(cfg, fixture_video, tmp_path):
    long_script = " ".join(["word"] * 40)  # 14s with the fake voice, window is 6s
    result = render_clip(
        RenderSpec(video=fixture_video, start=0, end=6, script=long_script), cfg,
        tmp_path / "c.mp4", tmp_path / "w", synth=fake_synth,
    )
    assert result.source_seconds <= cfg.settings.render.max_source_seconds
    assert result.duration > 10
    assert any("shorten the script" in w for w in result.warnings)


def test_window_over_cap_is_refused(cfg, fixture_video, tmp_path):
    with pytest.raises(ValueError, match="cap"):
        render_clip(RenderSpec(video=fixture_video, start=0, end=15, script="hi"), cfg,
                    tmp_path / "c.mp4", tmp_path / "w", synth=fake_synth)


def test_window_outside_source_is_refused(cfg, fixture_video, tmp_path):
    with pytest.raises(ValueError, match="outside the source"):
        render_clip(RenderSpec(video=fixture_video, start=28, end=36, script="hi"), cfg,
                    tmp_path / "c.mp4", tmp_path / "w", synth=fake_synth)


def test_cli_render(fixture_video, tmp_path, monkeypatch):
    monkeypatch.setenv("CLIPPER_HOME", str(tmp_path))
    from clipper import config

    config.get_config.cache_clear()
    monkeypatch.setattr("clipper.voice.get_synthesizer", lambda provider: fake_synth)
    monkeypatch.setattr("clipper.edit.compose.get_synthesizer", lambda provider: fake_synth)
    out = tmp_path / "o.mp4"
    result = CliRunner().invoke(app, [
        "render", "--video", str(fixture_video), "--start", "5", "--end", "13",
        "--script", SCRIPT, "--title", "T", "--out", str(out),
    ])
    config.get_config.cache_clear()
    assert result.exit_code == 0, result.output
    assert probe(out).height == 1920


# --- pure pieces -----------------------------------------------------------------

def test_crop_box_landscape_and_portrait():
    box = crop_box(1280, 720)
    assert (box.w, box.h, box.x, box.y) == (404, 720, 438, 0)
    assert crop_box(1280, 720, center_x=0.0).x == 0
    assert crop_box(1280, 720, center_x=1.0).x + 404 <= 1280
    tall = crop_box(720, 1600)  # taller than 9:16: trim top and bottom
    assert tall.w == 720 and tall.h == 1280 and tall.y == 160
    assert all(v % 2 == 0 for v in (box.x, box.w, box.h, tall.y, tall.h))


def test_pick_center_x(fixture_video):
    assert pick_center_x(fixture_video, 0, 4, "center") == 0.5
    assert pick_center_x(fixture_video, 0, 4, "face") == 0.5  # no face in test patterns
    with pytest.raises(ValueError):
        pick_center_x(fixture_video, 0, 4, "wat")


def test_ass_helpers():
    assert ass_color("#FFD400") == "&H0000D4FF"
    assert ass_time(3725.456) == "1:02:05.46"
    assert ass_escape("a{b}\nc") == "a(b)\\Nc"


def test_captions_karaoke_and_grouping(cfg):
    words = [WordTiming(text=t, start=i * 0.4, end=i * 0.4 + 0.35) for i, t in enumerate("one two three four five".split())]
    assert [len(g) for g in group_words(words, 3)] == [3, 2]
    pause = words[:2] + [WordTiming(text="late", start=5.0, end=5.3)]
    assert [len(g) for g in group_words(pause, 3)] == [2, 1]  # long pause starts a new caption
    ass = build_ass(words, cfg.style("bold-yellow"), total_duration=3.0, offset=0.25, title="Hi", credit="Src")
    dialogue = [l for l in ass.splitlines() if l.startswith("Dialogue")]
    assert len(dialogue) == 4  # title, credit, 2 captions
    assert "{\\k40}ONE {\\k40}TWO {\\k35}THREE" in ass.replace("} ", "} ")
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass


def test_estimate_word_timings_covers_duration():
    timings = estimate_word_timings("a bb cccc", 3.0)
    assert timings[0].start < timings[-1].end <= 3.0 + 1e-6
    assert all(a.end <= b.start + 1e-9 for a, b in zip(timings, timings[1:]))
    assert estimate_word_timings("", 2.0) == []


def test_voice_provider_switch():
    assert callable(get_synthesizer("edge"))
    with pytest.raises(NotImplementedError):
        get_synthesizer("kokoro")
    with pytest.raises(ValueError):
        get_synthesizer("nope")


def test_restore_punctuation_and_sentence_breaks(cfg):
    from clipper.voice import restore_punctuation

    text = "Looks fine. Four scene cuts, zero headaches!"
    bare = [WordTiming(text=t, start=i * 0.3, end=i * 0.3 + 0.25) for i, t in enumerate(
        "looks fine four scene cuts zero headaches".split())]
    fixed = restore_punctuation(text, bare)
    assert [w.text for w in fixed] == ["Looks", "fine.", "Four", "scene", "cuts,", "zero", "headaches!"]
    # a caption never spans a sentence end, even though only 2 words precede it
    assert [len(g) for g in group_words(fixed, 3)] == [2, 3, 2]
    # words that do not match the script are left alone instead of corrupting timings
    odd = [WordTiming(text="zzz", start=0, end=0.2)]
    assert restore_punctuation(text, odd) == odd


def test_voiceover_that_just_fits_does_not_warn(cfg, fixture_video, tmp_path):
    """needed = 0.25 delay + 4.2501 voice + 0.5 tail = 5.0001s against a 5s window: fits."""
    def just_fits(text, out_path, voice, rate="+0%"):
        fake_synth(text, out_path, voice, rate)
        return VoiceResult(audio_path=out_path, duration=4.2501, words=[WordTiming(text="hi", start=0, end=0.4)])

    result = render_clip(RenderSpec(video=fixture_video, start=2, end=7, script="hi"), cfg,
                         tmp_path / "c.mp4", tmp_path / "w", synth=just_fits)
    assert result.warnings == [] and result.source_seconds == 5
    assert probe(tmp_path / "c.mp4").duration == pytest.approx(5.0, abs=0.1)
