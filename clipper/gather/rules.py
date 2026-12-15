"""Originality guard 3 as code: how many third-party seconds one clip may use.

The cap depends on the license. Licensed or stock footage may fill a short clip; footage under the
default YouTube license gets a shorter leash because it needs your own clearance to monetize.
Both a per-piece cap and a per-clip total apply, and the render cap (render.max_source_seconds) is
the ceiling above all of it.
"""

from __future__ import annotations

from clipper.config import Config


class ThirdPartyLimit(ValueError):
    """A plan would use more third-party footage than the rules allow."""


def source_cap(cfg: Config, license_code: str | None) -> float:
    """Most seconds one clip may take from a single asset with this license."""
    table = cfg.settings.gather.seconds_by_license
    per_license = table.get(license_code or "unknown", table.get("unknown", 3.0))
    return min(per_license, cfg.settings.render.max_source_seconds)


def check_pieces(cfg: Config, pieces: list[tuple]) -> None:
    """Validate one clip's third-party footage. Raises ThirdPartyLimit with the reason.

    Each piece is (seconds, license) or (seconds, license, asset_id). Pieces that share an asset id
    add up, so cutting one video into three shots does not triple its allowance.
    """
    per_asset: dict[object, tuple[float, str | None]] = {}
    for i, piece in enumerate(pieces):
        seconds, license_code = piece[0], piece[1]
        key = piece[2] if len(piece) > 2 and piece[2] is not None else ("piece", i)
        spent, _ = per_asset.get(key, (0.0, license_code))
        per_asset[key] = (spent + seconds, license_code)
    total = 0.0
    for spent, license_code in per_asset.values():
        cap = source_cap(cfg, license_code)
        if spent > cap + 1e-6:
            raise ThirdPartyLimit(
                f"{spent:.1f}s of footage from one '{license_code}' asset exceeds the {cap:g}s cap for that license "
                "(originality guard 3; see gather.seconds_by_license in config/settings.yaml)"
            )
        total += spent
    limit = cfg.settings.gather.max_total_source_s
    if total > limit + 1e-6:
        raise ThirdPartyLimit(
            f"{total:.1f}s of third-party footage in one clip exceeds the {limit:g}s total cap "
            "(originality guard 3; see gather.max_total_source_s)"
        )
