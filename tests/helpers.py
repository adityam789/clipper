"""Test doubles: a fake TTS that needs no network."""

from __future__ import annotations

import subprocess
from pathlib import Path

from clipper.media import probe
from clipper.voice import VoiceResult, WordTiming

SECONDS_PER_WORD = 0.35


def fake_synth(text: str, out_path: Path, voice: str, rate: str = "+0%") -> VoiceResult:
    """Sine 'speech' whose length follows the word count, with evenly spaced word timings."""
    words = text.split()
    duration = max(len(words) * SECONDS_PER_WORD, 0.5)
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"sine=frequency=300:sample_rate=24000:duration={duration}", "-c:a", "libmp3lame", str(out_path)],
        check=True,
    )
    timings = [
        WordTiming(text=w, start=i * SECONDS_PER_WORD, end=(i + 1) * SECONDS_PER_WORD - 0.03)
        for i, w in enumerate(words)
    ]
    return VoiceResult(audio_path=out_path, duration=probe(out_path).duration, words=timings)
