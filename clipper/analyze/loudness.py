"""Loudness analysis via ffmpeg's ebur128 filter: integrated level and loudness peaks."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

from pydantic import BaseModel

from clipper.system import require_ffmpeg

_INTEGRATED = re.compile(r"Integrated loudness:\s*\n\s*I:\s*(-?[\d.]+|-inf)\s*LUFS")
_PTS = re.compile(r"pts_time:([\d.]+)")
_MOMENTARY = re.compile(r"lavfi\.r128\.M=(-?[\d.]+|-inf)")
SILENCE_FLOOR = -70.0  # LUFS; below this the absolute gate treats audio as silence


def integrated_lufs(path: Path) -> float | None:
    """Integrated loudness of a file's audio in LUFS, or None if it is silent."""
    require_ffmpeg()
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-i", str(path), "-vn", "-af", "ebur128", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    m = _INTEGRATED.search(proc.stderr)
    if not m or m.group(1) == "-inf":
        return None
    value = float(m.group(1))
    return value if value > SILENCE_FLOOR else None


def gain_to_target_db(path: Path, target_lufs: float = -16.0, max_gain_db: float = 12.0) -> float:
    """dB gain that brings a file to `target_lufs`, clamped. Silent audio gets 0 (no NaN risk)."""
    level = integrated_lufs(path)
    if level is None:
        return 0.0
    return max(-max_gain_db, min(max_gain_db, target_lufs - level))


class LoudnessPeak(BaseModel):
    time: float  # seconds
    lufs: float  # momentary (400 ms) loudness at the peak


class LoudnessProfile(BaseModel):
    times: list[float]
    momentary: list[float]  # LUFS every 100 ms; silence is floored at -70

    def peaks(self, n: int = 5, min_separation: float = 4.0) -> list[LoudnessPeak]:
        """The n loudest moments, at least `min_separation` seconds apart."""
        order = sorted(range(len(self.times)), key=lambda i: self.momentary[i], reverse=True)
        chosen: list[LoudnessPeak] = []
        for i in order:
            if self.momentary[i] <= SILENCE_FLOOR:
                break
            if all(abs(self.times[i] - p.time) >= min_separation for p in chosen):
                chosen.append(LoudnessPeak(time=self.times[i], lufs=self.momentary[i]))
                if len(chosen) == n:
                    break
        return sorted(chosen, key=lambda p: p.time)

    def mean_between(self, start: float, end: float) -> float:
        vals = [m for t, m in zip(self.times, self.momentary) if start <= t < end]
        return sum(vals) / len(vals) if vals else SILENCE_FLOOR


def loudness_profile(path: Path) -> LoudnessProfile:
    """Momentary loudness over time, read from ebur128 frame metadata."""
    require_ffmpeg()
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-nostdin", "-i", str(path), "-vn",
         "-af", "ebur128=metadata=1,ametadata=mode=print:key=lavfi.r128.M:file=-", "-f", "null", "-"],
        capture_output=True, text=True,
    )
    times: list[float] = []
    values: list[float] = []
    pending: float | None = None
    for line in proc.stdout.splitlines():
        if (m := _PTS.search(line)):
            pending = float(m.group(1))
        elif (m := _MOMENTARY.search(line)) and pending is not None:
            raw = m.group(1)
            times.append(pending)
            values.append(SILENCE_FLOOR if raw == "-inf" else max(float(raw), SILENCE_FLOOR))
            pending = None
    return LoudnessProfile(times=times, momentary=values)
