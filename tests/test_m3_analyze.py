from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from clipper.analyze.candidates import build_candidates
from clipper.analyze.loudness import LoudnessProfile, gain_to_target_db, integrated_lufs, loudness_profile
from clipper.analyze.scenes import cut_times, detect_scenes
from clipper.analyze.transcribe import Transcript, TSegment, TWord, transcribe


def make_transcript(spans):
    """spans: [(start, end, text)] -> Transcript with evenly spaced words."""
    segs = []
    for start, end, text in spans:
        words = text.split()
        step = (end - start) / len(words)
        segs.append(TSegment(start=start, end=end, text=text, words=[
            TWord(text=w, start=start + i * step, end=start + (i + 1) * step) for i, w in enumerate(words)]))
    return Transcript(duration=30, model="base", segments=segs)


def test_loudness_profile_finds_the_burst(fixture_video):
    profile = loudness_profile(fixture_video)
    assert len(profile.times) > 250  # one reading per 100 ms
    top = profile.peaks(n=1)[0]
    assert 14.0 <= top.time <= 19.0  # burst is 14-18s, momentary window lags a little
    assert profile.mean_between(15, 17) > profile.mean_between(2, 10) + 10


def test_peaks_respect_separation():
    profile = LoudnessProfile(times=[i / 10 for i in range(100)], momentary=[-30 + (i % 50) for i in range(100)])
    peaks = profile.peaks(n=5, min_separation=3.0)
    assert all(b.time - a.time >= 3.0 for a, b in zip(peaks, peaks[1:]))


def test_integrated_and_gain(fixture_video, tmp_path):
    level = integrated_lufs(fixture_video)
    assert level is not None and -40 < level < -5
    assert gain_to_target_db(fixture_video, -16.0) == pytest.approx(-16.0 - level, abs=0.01)


def test_silence_gets_zero_gain(tmp_path):
    import subprocess

    wav = tmp_path / "silence.wav"
    subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
                    "anullsrc=r=24000:cl=mono", "-t", "1", str(wav)], check=True)
    assert integrated_lufs(wav) is None
    assert gain_to_target_db(wav) == 0.0


def test_scene_detection_finds_the_four_cuts(fixture_video, tmp_path):
    cache = tmp_path / "scenes.json"
    scenes = detect_scenes(fixture_video, 27.0, cache=cache)
    cuts = cut_times(scenes)
    assert len(cuts) == 4
    for got, want in zip(cuts, [6, 12, 18, 24]):
        assert got == pytest.approx(want, abs=0.2)
    assert [s.model_dump() for s in detect_scenes(fixture_video, cache=cache)] == [s.model_dump() for s in scenes]
    assert json.loads(cache.read_text())  # cached


class FakeWhisper:
    def __init__(self):
        self.calls = 0

    def transcribe(self, path, **kwargs):
        self.calls += 1
        assert kwargs["word_timestamps"] is True
        seg = SimpleNamespace(start=1.0, end=3.0, text=" hello there", words=[
            SimpleNamespace(word=" hello", start=1.0, end=1.5), SimpleNamespace(word=" there", start=1.5, end=3.0)])
        return iter([seg]), SimpleNamespace(language="en", duration=30.0)


def test_transcribe_parses_and_caches(cfg, tmp_path):
    model, cache = FakeWhisper(), tmp_path / "t.json"
    first = transcribe(tmp_path / "x.mp4", cfg.settings.analysis, cache=cache, model=model)
    assert first.text == "hello there" and first.words_between(0, 2)[0].text == " hello"
    assert first.text_between(1.4, 2.0) == "hello there"
    second = transcribe(tmp_path / "x.mp4", cfg.settings.analysis, cache=cache, model=model)
    assert model.calls == 1 and second == first  # served from cache


def test_candidates_prefer_the_loud_spoken_moment(cfg, fixture_video):
    transcript = make_transcript([
        (1.0, 5.0, "intro words about nothing much at all here"),
        (14.0, 19.0, "this is the moment where the loud thing actually happens right now"),
        (24.0, 28.0, "wrap up words that nobody will remember later"),
    ])
    scenes = detect_scenes(fixture_video, 27.0)
    candidates = build_candidates(transcript, scenes, loudness_profile(fixture_video), 30.0, cfg.settings.analysis)
    a = cfg.settings.analysis
    assert 1 <= len(candidates) <= a.candidates
    assert [c.id for c in candidates] == list(range(1, len(candidates) + 1))
    assert all(a.window_min_s - 1e-6 <= c.duration <= a.window_max_s + 1e-6 for c in candidates)
    assert all(0 <= c.start < c.end <= 30.0 for c in candidates)
    best = candidates[0]
    assert best.start < 18 and best.end > 14, f"best window {best.start}-{best.end} misses the burst"
    assert "loud thing" in best.text
    # no two shortlisted windows are near-duplicates
    for i, x in enumerate(candidates):
        for y in candidates[i + 1:]:
            overlap = max(0, min(x.end, y.end) - max(x.start, y.start))
            assert overlap / min(x.duration, y.duration) < 0.5


def test_candidates_work_without_speech(cfg, fixture_video):
    empty = Transcript(duration=30, model="base", segments=[])
    candidates = build_candidates(empty, detect_scenes(fixture_video), loudness_profile(fixture_video), 30.0, cfg.settings.analysis)
    assert candidates and all(c.text == "" for c in candidates)


def test_short_video_has_no_candidates(cfg):
    out = build_candidates(Transcript(model="base"), [], LoudnessProfile(times=[], momentary=[]), 3.0, cfg.settings.analysis)
    assert out == []


def test_decode_audio_16k(fixture_video):
    from clipper.analyze.transcribe import decode_audio_16k

    samples = decode_audio_16k(fixture_video)
    assert samples.dtype.name == "float32" and samples.ndim == 1
    assert len(samples) == pytest.approx(30 * 16000, rel=0.01)
    assert abs(samples[14 * 16000 : 18 * 16000]).max() > 5 * abs(samples[2 * 16000 : 10 * 16000]).max()  # the burst
