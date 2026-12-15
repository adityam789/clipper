"""Find scenes that are text slates (title cards, end cards, infographics), which make poor B-roll.

A slate is mostly pale background: in real footage no scene's midpoint frame was more than about a
quarter bright pixels, while slates were above 80%. The cut-off sits in between.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np

from clipper.analyze.scenes import Scene

SLATE_BRIGHT_FRACTION = 0.5
SIZE = 48


def bright_fraction(media: Path, t: float) -> float | None:
    """Share of pixels brighter than 200/255 in the frame at time t (None if the frame cannot be read)."""
    proc = subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-nostdin", "-ss", f"{t:.2f}", "-i", str(media), "-frames:v", "1",
         "-vf", f"scale={SIZE}:{SIZE},format=gray", "-f", "rawvideo", "-"],
        capture_output=True,
    )
    data = np.frombuffer(proc.stdout, dtype=np.uint8)
    return float((data > 200).mean()) if data.size == SIZE * SIZE else None


def slate_ranges(media: Path, scenes: list[Scene], *, cache: Path | None = None) -> list[tuple[float, float]]:
    """(start, end) of every scene whose middle frame looks like a text slate."""
    if cache and cache.exists():
        return [tuple(r) for r in json.loads(cache.read_text())]
    out = []
    for sc in scenes:
        frac = bright_fraction(media, (sc.start + sc.end) / 2)
        if frac is not None and frac > SLATE_BRIGHT_FRACTION:
            out.append((sc.start, sc.end))
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps(out))
    return out
