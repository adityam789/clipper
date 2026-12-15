"""Guard 5: is a new script too close to a recent one?

Lexical, not neural: cosine similarity over content words and adjacent word pairs. It needs no
model download and catches the failure that matters here (the writer reusing the same
phrases and structure clip after clip). It does not see paraphrases; that would need
sentence embeddings (an optional dependency, not built yet).
"""

from __future__ import annotations

import math
import re
from collections import Counter

_STOP = frozenset(
    "a an the and or but if so of to in on at by for with from as is are was were be been being it its this that "
    "these those he she they we you i his her their our your my me him them us not no do does did have has had "
    "will would can could should may might more most than then there here what which who whom how why when where "
    "just very also into about over out up down off all any each".split()
)


def _features(text: str) -> Counter[str]:
    words = [w for w in re.findall(r"[a-z0-9']+", text.lower()) if w not in _STOP]
    feats: Counter[str] = Counter(words)
    feats.update(f"{a} {b}" for a, b in zip(words, words[1:]))
    return feats


def similarity(a: str, b: str) -> float:
    """Cosine similarity of two texts, 0 (nothing shared) to 1 (same words)."""
    fa, fb = _features(a), _features(b)
    dot = sum(n * fb[k] for k, n in fa.items() if k in fb)
    norm = math.sqrt(sum(n * n for n in fa.values())) * math.sqrt(sum(n * n for n in fb.values()))
    return dot / norm if norm else 0.0


def most_similar(text: str, history: list[str]) -> tuple[float, str | None]:
    """The best score against `history` and the text it matched (None when history is empty)."""
    best, best_text = 0.0, None
    for old in history:
        score = similarity(text, old)
        if score > best:
            best, best_text = score, old
    return best, best_text


def same_opening(text: str, history: list[str], words: int) -> str | None:
    """The recent text that begins with the same first `words` words, if any."""
    if words <= 0:
        return None
    head = re.findall(r"[a-z0-9']+", text.lower())[:words]
    if len(head) < words:
        return None
    return next((old for old in history if re.findall(r"[a-z0-9']+", old.lower())[:words] == head), None)


def similarity_problem(text: str, history: list[str], threshold: float, opening_words: int, opening_window: int) -> str | None:
    """A message for the model if `text` is too close to a recent script, else None."""
    if not history:
        return None
    score, other = most_similar(text, history)
    if other is not None and score >= threshold:
        return (
            f"too similar to a recent clip ({score:.0%} overlap with: \"{other[:90]}\"). "
            "Take a different angle, use different words and a different opening"
        )
    twin = same_opening(text, history[:opening_window], opening_words)
    if twin is not None:
        return (
            f"starts with the same {opening_words} words as a recent clip (\"{twin[:60]}\"). "
            "Open differently so clips do not look like one template"
        )
    return None
