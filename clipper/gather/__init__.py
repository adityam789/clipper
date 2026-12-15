"""Stage 3, the gatherer: articles, licensed video and stock footage, each recorded with its license."""

from __future__ import annotations

from clipper.trends import USER_AGENT  # honest, generic client name; no personal details


class GatherError(RuntimeError):
    """One gatherer failed (offline, blocked, no key, nothing usable). The caller warns and carries on."""
