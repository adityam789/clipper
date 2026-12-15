"""9:16 reframing: where to cut the vertical window out of a landscape frame."""

from __future__ import annotations

import statistics
from pathlib import Path

from pydantic import BaseModel


class CropBox(BaseModel):
    x: int
    y: int
    w: int
    h: int


def _even(n: float) -> int:
    return max(2, int(n) // 2 * 2)


def crop_box(src_w: int, src_h: int, out_w: int = 1080, out_h: int = 1920, center_x: float = 0.5) -> CropBox:
    """Largest out_w:out_h window inside the source, horizontally centred on `center_x` (0..1)."""
    target = out_w / out_h
    if src_w / src_h > target:  # wider than 9:16: keep full height, cut the sides
        h = _even(src_h)
        w = min(_even(h * target), _even(src_w))
        x = int(center_x * src_w - w / 2)
        x = max(0, min(x, src_w - w)) // 2 * 2
        return CropBox(x=x, y=0, w=w, h=h)
    # already taller than 9:16: keep full width, trim top and bottom evenly
    w = _even(src_w)
    h = min(_even(w / target), _even(src_h))
    y = (src_h - h) // 2 // 2 * 2
    return CropBox(x=0, y=y, w=w, h=h)


def face_center_x(video: Path, start: float, end: float, samples: int = 8) -> float | None:
    """Median horizontal centre (0..1) of the largest face over a few frames, or None if no face."""
    import cv2

    cascade_path = Path(getattr(getattr(cv2, "data", None), "haarcascades", "")) / "haarcascade_frontalface_default.xml"
    if not cascade_path.exists():
        return None
    detector = cv2.CascadeClassifier(str(cascade_path))
    cap = cv2.VideoCapture(str(video))
    try:
        if not cap.isOpened():
            return None
        centers = []
        for i in range(samples):
            t = start + (end - start) * (i + 0.5) / samples
            cap.set(cv2.CAP_PROP_POS_MSEC, t * 1000)
            ok, frame = cap.read()
            if not ok:
                continue
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            faces = detector.detectMultiScale(gray, scaleFactor=1.1, minNeighbors=5, minSize=(60, 60))
            if len(faces):
                x, _, w, _ = max(faces, key=lambda f: f[2] * f[3])
                centers.append((x + w / 2) / frame.shape[1])
        return statistics.median(centers) if centers else None
    finally:
        cap.release()


def pick_center_x(video: Path, start: float, end: float, mode: str) -> float:
    """`center` is always 0.5; `face` falls back to 0.5 when no face is found."""
    if mode == "face":
        found = face_center_x(video, start, end)
        if found is not None:
            return found
    elif mode != "center":
        raise ValueError(f"unknown crop mode '{mode}' (use center or face)")
    return 0.5
