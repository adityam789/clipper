"""Generate tests/fixtures/cc.mp4: a synthetic 30s 1280x720 clip (ffmpeg testsrc + sine).

Synthetic on purpose: no licence questions and no downloads. Five different test
patterns give four hard scene cuts (6, 12, 18, 24s). Audio is a quiet tone with
one loud burst at 14-18s so loudness peak detection has something to find.
Run: uv run python tests/fixtures/make_fixture.py
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SOURCES = ["testsrc", "testsrc2", "smptebars", "rgbtestsrc", "yuvtestsrc"]


def make_fixture(out: Path, seconds_per_scene: int = 6, size: str = "1280x720") -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    total = seconds_per_scene * len(SOURCES)
    cmd = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y"]
    for name in SOURCES:
        cmd += ["-f", "lavfi", "-i", f"{name}=size={size}:rate=30:duration={seconds_per_scene}"]
    cmd += [
        "-f", "lavfi", "-i", f"sine=frequency=220:sample_rate=48000:duration={total}",
        "-f", "lavfi", "-i", f"sine=frequency=880:sample_rate=48000:duration=4",
    ]
    n = len(SOURCES)
    graph = (
        "".join(f"[{i}:v]" for i in range(n)) + f"concat=n={n}:v=1:a=0[v];"
        f"[{n}:a]volume=0.03[quiet];"  # about -30 dB
        f"[{n + 1}:a]volume=0.7,adelay=14000|14000,apad=whole_dur={total}[burst];"
        "[quiet][burst]amix=inputs=2:duration=first:normalize=0[a]"
    )
    cmd += [
        "-filter_complex", graph, "-map", "[v]", "-map", "[a]",
        "-c:v", "libx264", "-pix_fmt", "yuv420p", "-preset", "veryfast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k", "-t", str(total), str(out),
    ]
    subprocess.run(cmd, check=True)
    return out


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).with_name("cc.mp4")
    print(make_fixture(target))
