"""Voiceover stage. A provider switch like write/llm.py: edge-tts now, Kokoro or Piper later."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path

from pydantic import BaseModel


class WordTiming(BaseModel):
    text: str
    start: float  # seconds from the start of the voiceover audio
    end: float


class VoiceResult(BaseModel):
    audio_path: Path
    duration: float
    words: list[WordTiming]


# (text, out_path, voice, rate) -> VoiceResult
Synthesizer = Callable[[str, Path, str, str], VoiceResult]


def estimate_word_timings(text: str, duration: float, lead_in: float = 0.05) -> list[WordTiming]:
    """Spread words over `duration` in proportion to their length.

    Fallback for when a TTS backend returns audio without word boundaries.
    """
    words = text.split()
    if not words:
        return []
    weights = [len(w) + 1 for w in words]
    total = sum(weights)
    span = max(duration - lead_in, 0.01)
    out, t = [], lead_in
    for word, weight in zip(words, weights):
        end = t + span * weight / total
        out.append(WordTiming(text=word, start=t, end=end))
        t = end
    return out


def _norm(token: str) -> str:
    return re.sub(r"[^\w']", "", token.lower())


def restore_punctuation(text: str, words: list[WordTiming], lookahead: int = 3) -> list[WordTiming]:
    """Give boundary words back the punctuation of the script they came from.

    edge-tts reports bare words ("rice", not "rice."). Walking the script tokens in
    order lets captions break at sentence ends. Unmatched words are left unchanged.
    """
    tokens = text.split()
    out, j = [], 0
    for w in words:
        target = _norm(w.text)
        match = next((k for k in range(j, min(j + lookahead + 1, len(tokens))) if _norm(tokens[k]) == target), None)
        if match is None:
            out.append(w)
        else:
            out.append(w.model_copy(update={"text": tokens[match]}))
            j = match + 1
    return out


def get_synthesizer(provider: str) -> Synthesizer:
    if provider == "edge":
        from clipper.voice.edge import synthesize

        return synthesize
    if provider in ("kokoro", "piper"):
        raise NotImplementedError(
            f"voice provider '{provider}' is planned (offline backup) but not built yet; use 'edge'"
        )
    raise ValueError(f"unknown voice provider '{provider}' (known: edge)")
