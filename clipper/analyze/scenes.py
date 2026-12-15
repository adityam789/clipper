"""Scene-cut detection with PySceneDetect."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel


class Scene(BaseModel):
    start: float
    end: float


def detect_scenes(media: Path, threshold: float = 27.0, *, cache: Path | None = None) -> list[Scene]:
    """Hard cuts as scenes. A video with no cuts comes back as a single scene."""
    if cache and cache.exists():
        return [Scene.model_validate(s) for s in json.loads(cache.read_text())]

    from scenedetect import ContentDetector, detect

    pairs = detect(str(media), ContentDetector(threshold=threshold), show_progress=False)
    scenes = [Scene(start=a.seconds, end=b.seconds) for a, b in pairs]
    if cache:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(json.dumps([s.model_dump() for s in scenes]))
    return scenes


def cut_times(scenes: list[Scene]) -> list[float]:
    """Times where one scene ends and the next begins."""
    return [s.start for s in scenes[1:]]
