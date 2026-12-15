from __future__ import annotations

import re


def slugify(text: str, fallback: str = "clip") -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:48].strip("-")
    return slug or fallback
