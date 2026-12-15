"""edge-tts backend: free, online, unofficial endpoint (so keep a fallback in mind)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from clipper.media import probe
from clipper.voice import VoiceResult, WordTiming, estimate_word_timings, restore_punctuation

TICKS_PER_SECOND = 10_000_000  # edge-tts reports offsets in 100 ns units


async def _stream(text: str, out_path: Path, voice: str, rate: str) -> list[WordTiming]:
    import edge_tts

    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
    words: list[WordTiming] = []
    got_audio = False
    with open(out_path, "wb") as fh:
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                got_audio = True
                fh.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / TICKS_PER_SECOND
                words.append(
                    WordTiming(text=chunk["text"], start=start, end=start + chunk["duration"] / TICKS_PER_SECOND)
                )
    if not got_audio:
        raise RuntimeError("edge-tts returned no audio (voice name wrong, or the service is unreachable)")
    return words


def synthesize(text: str, out_path: Path, voice: str, rate: str = "+0%") -> VoiceResult:
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    words = asyncio.run(_stream(text, out_path, voice, rate))
    duration = probe(out_path).duration
    if not words:  # the service stopped sending boundaries: degrade, don't fail
        words = estimate_word_timings(text, duration)
    else:
        words = restore_punctuation(text, words)
    return VoiceResult(audio_path=out_path, duration=duration, words=words)
