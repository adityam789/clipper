"""Speech-to-text with word timestamps (faster-whisper, CPU int8)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from clipper.config import AnalysisSettings


class TWord(BaseModel):
    text: str
    start: float
    end: float


class TSegment(BaseModel):
    start: float
    end: float
    text: str
    words: list[TWord] = []


class Transcript(BaseModel):
    language: str = "en"
    duration: float = 0.0
    model: str = ""
    segments: list[TSegment] = []

    def words_between(self, start: float, end: float) -> list[TWord]:
        return [w for s in self.segments for w in s.words if w.end > start and w.start < end]

    def text_between(self, start: float, end: float) -> str:
        words = self.words_between(start, end)
        if words:
            return " ".join(w.text.strip() for w in words).strip()
        return " ".join(s.text.strip() for s in self.segments if s.end > start and s.start < end).strip()

    @property
    def text(self) -> str:
        return " ".join(s.text.strip() for s in self.segments).strip()


def decode_audio_16k(media: Path) -> Any:
    """Mono 16 kHz float32 samples via ffmpeg.

    faster-whisper decodes with PyAV by default, and its call breaks on newer PyAV releases
    (`metadata_errors`). ffmpeg is already a hard dependency, so we decode ourselves.
    """
    import numpy as np

    from clipper.system import require_ffmpeg

    require_ffmpeg()
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-i", str(media),
         "-vn", "-ac", "1", "-ar", "16000", "-f", "f32le", "-"],
        capture_output=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"could not decode audio from {media}: {proc.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(proc.stdout, dtype=np.float32)


class _WhisperAdapter:
    """faster-whisper's WhisperModel, fed audio decoded by ffmpeg instead of PyAV."""

    def __init__(self, settings: AnalysisSettings):
        from faster_whisper import WhisperModel

        self._model = WhisperModel(settings.whisper_model, device="cpu", compute_type=settings.whisper_compute_type)

    def transcribe(self, path: str, **kwargs):
        return self._model.transcribe(decode_audio_16k(Path(path)), **kwargs)


def _load_model(settings: AnalysisSettings) -> Any:
    return _WhisperAdapter(settings)


def transcribe(
    media: Path,
    settings: AnalysisSettings,
    *,
    cache: Path | None = None,
    model: Any = None,
) -> Transcript:
    """Transcribe `media`. Results are cached as JSON so the stage can be rerun for free.

    `model` is injectable (anything with faster-whisper's `.transcribe`) so tests stay offline.
    """
    if cache and cache.exists():
        cached = Transcript.model_validate_json(cache.read_text())
        if cached.model == settings.whisper_model:
            return cached

    model = model or _load_model(settings)
    segments, info = model.transcribe(str(media), word_timestamps=True, vad_filter=True, beam_size=1)
    out = Transcript(
        language=getattr(info, "language", "en") or "en",
        duration=float(getattr(info, "duration", 0.0) or 0.0),
        model=settings.whisper_model,
        segments=[
            TSegment(
                start=float(seg.start),
                end=float(seg.end),
                text=seg.text,
                words=[TWord(text=w.word, start=float(w.start), end=float(w.end)) for w in (seg.words or [])],
            )
            for seg in segments  # lazy generator: transcription happens here
        ],
    )
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(out.model_dump_json())
    return out
