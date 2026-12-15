"""Turn transcript + scene cuts + loudness into a short list of candidate windows.

The LLM is better at "which of these six moments is best" than at inventing
timestamps, so heuristics shortlist and the LLM chooses and writes.
"""

from __future__ import annotations

from pydantic import BaseModel

from clipper.analyze.loudness import LoudnessProfile
from clipper.analyze.scenes import Scene, cut_times
from clipper.analyze.transcribe import Transcript
from clipper.config import AnalysisSettings


class Candidate(BaseModel):
    id: int  # 1-based, in rank order (1 = best by heuristics)
    start: float
    end: float
    score: float
    text: str  # what is said in the window (context for the writer, never to be copied)
    peak_lufs: float | None = None
    starts_on_cut: bool = False
    cuts_inside: int = 0

    @property
    def duration(self) -> float:
        return self.end - self.start


def _clamp01(x: float) -> float:
    return max(0.0, min(1.0, x))


def _overlap(a_start: float, a_end: float, b_start: float, b_end: float) -> float:
    return max(0.0, min(a_end, b_end) - max(a_start, b_start))


def build_candidates(
    transcript: Transcript,
    scenes: list[Scene],
    loudness: LoudnessProfile,
    duration: float,
    settings: AnalysisSettings,
) -> list[Candidate]:
    lo, target, hi = settings.window_min_s, settings.window_target_s, settings.window_max_s
    cuts = cut_times(scenes)
    peaks = loudness.peaks(n=6, min_separation=settings.window_min_s)

    # Where could a good window begin? Sentence starts, scene starts, just before loud peaks,
    # plus a coarse grid so silent or music-only videos still get candidates.
    starts: set[float] = {s.start for s in transcript.segments}
    starts |= {s.start for s in scenes}
    starts |= {max(p.time - 2.0, 0.0) for p in peaks}
    starts |= {float(t) for t in range(0, int(duration), 3)}

    global_vals = sorted(loudness.momentary)
    median = global_vals[len(global_vals) // 2] if global_vals else -70.0
    peak_max = global_vals[-1] if global_vals else -70.0
    seg_ends = [s.end for s in transcript.segments]

    raw: list[Candidate] = []
    for start in sorted(starts):
        if start + lo > duration + 1e-6:
            continue
        # Prefer ending where a sentence ends, inside [lo, hi]; else just use the target length.
        ends = [e for e in seg_ends if start + lo <= e <= start + hi]
        end = min(ends, key=lambda e: abs(e - (start + target))) if ends else start + target
        end = min(end, duration, start + hi)
        if end - start < lo - 1e-6:
            continue

        window_vals = [m for t, m in zip(loudness.times, loudness.momentary) if start <= t < end]
        peak = max(window_vals) if window_vals else None
        loud = _clamp01((peak - median) / (peak_max - median)) if peak is not None and peak_max > median else 0.0
        speech = _clamp01(len(transcript.words_between(start, end)) / ((end - start) * 3.0))
        on_cut = any(abs(start - c) <= 0.5 for c in cuts) or start < 0.5
        inside = sum(1 for c in cuts if start + 1.0 < c < end - 1.0)
        score = 0.45 * loud + 0.35 * speech + 0.20 * (1.0 if on_cut else 0.0) - 0.10 * min(inside, 3)
        raw.append(
            Candidate(
                id=0, start=round(start, 2), end=round(end, 2), score=round(score, 4),
                text=transcript.text_between(start, end), peak_lufs=peak,
                starts_on_cut=on_cut, cuts_inside=inside,
            )
        )

    raw.sort(key=lambda c: c.score, reverse=True)
    chosen: list[Candidate] = []
    for cand in raw:
        shorter = min(cand.duration, *(c.duration for c in chosen)) if chosen else cand.duration
        if all(_overlap(cand.start, cand.end, c.start, c.end) / shorter < 0.5 for c in chosen):
            chosen.append(cand)
        if len(chosen) == settings.candidates:
            break
    return [c.model_copy(update={"id": i}) for i, c in enumerate(chosen, start=1)]
