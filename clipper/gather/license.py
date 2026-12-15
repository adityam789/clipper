"""License handling: record it on every asset and show it as an on-screen credit."""

from __future__ import annotations

# Licenses we are comfortable building clips on (originality guard 3).
PREFERRED = {"cc-by", "pd", "pexels", "pixabay", "local"}


def classify_youtube_license(info: dict) -> str:
    """Map yt-dlp's `license` field to our short codes."""
    text = (info.get("license") or "").lower()
    if "creative commons" in text:
        return "cc-by"
    return "standard"  # the default YouTube license: reuse needs permission or strong transformation


def credit_line(license_code: str, creator: str | None, title: str | None = None) -> str:
    who = creator or title or "original creator"
    suffix = {
        "cc-by": f"{who} (CC BY)",
        "pd": f"{who} (public domain)",
        "pexels": f"{who} on Pexels",
        "pixabay": f"{who} on Pixabay",
    }.get(license_code, f"{who} on YouTube" if license_code == "standard" else who)
    return f"Source: {suffix}"


def license_warning(license_code: str) -> str | None:
    if license_code in PREFERRED:
        return None
    return (
        f"license is '{license_code}' (not CC, public domain or stock). Clipper keeps third-party footage to a "
        "few seconds, reframed, with credit, but you need your own clearance to monetize it. "
        "Prefer CC-BY sources (YouTube's Creative Commons filter)."
    )


def montage_credit(sources: list[tuple[str, str | None, str | None]]) -> str:
    """One credit line for several shots: 'Footage: Ana Lee (Pexels) · NASA (public domain)'.

    `sources` holds (license, creator, title) per shot; repeats are listed once.
    """
    labels = {"cc-by": "CC BY", "pd": "public domain", "pexels": "Pexels", "pixabay": "Pixabay",
              "standard": "YouTube", "local": "", "reference": ""}
    seen: list[str] = []
    for license_code, creator, title in sources:
        who = creator or title or "original creator"
        label = labels.get(license_code, license_code)
        entry = f"{who} ({label})" if label else who
        if entry not in seen:
            seen.append(entry)
    return "Footage: " + " · ".join(seen)
