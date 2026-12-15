"""System dependency checks. ffmpeg is not a pip package, so fail early and clearly."""

from __future__ import annotations

import shutil
import subprocess


class MissingDependency(RuntimeError):
    """A required external program is not available."""


INSTALL_HINT = "macOS: `brew install ffmpeg`; Debian/Ubuntu: `sudo apt install ffmpeg`."


def require_ffmpeg() -> None:
    """Raise MissingDependency unless both ffmpeg and ffprobe are on PATH."""
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise MissingDependency(
            f"{' and '.join(missing)} not found on PATH. Clipper needs ffmpeg. {INSTALL_HINT}"
        )


def ffmpeg_has_filter(name: str) -> bool:
    """True if this ffmpeg build ships the filter (the `ass` filter needs libass)."""
    require_ffmpeg()
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-filters"], capture_output=True, text=True, check=False
    ).stdout
    return any(line.split()[1:2] == [name] for line in out.splitlines() if line.strip())
