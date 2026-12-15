"""Stage 5, the writer: pick the best candidate window and write the original take.

Output is validated against `PlanDraft` plus the originality guards; an invalid reply is
sent back to the model with the exact problems (up to llm.max_attempts tries).
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError, field_validator

from clipper.analyze.candidates import Candidate
from clipper.config import Config
from clipper.guards import find_sensitive, sensitive_message
from clipper.models import ClipPlan, Segment
from clipper.write.llm import LLMFn, parse_json_object
from clipper.write.similarity import similarity_problem

PROMPT_DIR = Path(__file__).parent / "prompts"


class PlanError(RuntimeError):
    """The model never produced a plan that passes validation."""


class SensitiveTopicError(PlanError):
    """Guard 7: tragedies, health, finance and legal topics are skipped by default."""


class PlanDraft(BaseModel):
    """The JSON the LLM must return."""

    reason: str = ""  # the model's one-line justification; helps it choose, not stored
    candidate: int
    hook: str = Field(min_length=3)
    script: str = Field(min_length=3)
    on_screen_text: list[str] = Field(default_factory=list, max_length=3)
    title: str = Field(min_length=3, max_length=70)
    description: str = Field(default="", max_length=400)
    hashtags: list[str] = Field(default_factory=list, max_length=8)
    sensitive: bool = False
    sensitive_reason: str = ""

    @field_validator("hook", "script", "title", "description", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("hashtags", mode="after")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        cleaned = ["#" + re.sub(r"\W+", "", t.lstrip("#")) for t in v if isinstance(t, str)]
        return [t for t in cleaned if len(t) > 1]

    @field_validator("on_screen_text", mode="after")
    @classmethod
    def _short_text(cls, v: list[str]) -> list[str]:
        return [t.strip()[:40] for t in v if isinstance(t, str) and t.strip()]


def word_budget(window_s: float, cfg: Config) -> tuple[int, int]:
    """(min_words, max_words) for hook+script so the voiceover fits the window."""
    r = cfg.settings.render
    speaking_s = max(window_s - r.voice_delay_s - r.tail_s, 1.0)
    max_words = math.floor(speaking_s * cfg.settings.analysis.words_per_second)
    return max(6, round(max_words * 0.6)), max_words


def _words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9']+", text.lower())


def longest_shared_run(script: str, source: str) -> int:
    """Length of the longest run of consecutive words that appears in both texts."""
    a, b = _words(script), _words(source)
    if not a or not b:
        return 0
    prev = [0] * (len(b) + 1)
    best = 0
    for i in range(1, len(a) + 1):
        cur = [0] * (len(b) + 1)
        for j in range(1, len(b) + 1):
            if a[i - 1] == b[j - 1]:
                cur[j] = prev[j - 1] + 1
                best = max(best, cur[j])
        prev = cur
    return best


_NOT_NAMES = {"i", "i'm", "i'll", "i've", "i'd"}


def ungrounded_terms(text: str, source: str) -> list[str]:
    """Numbers and mid-sentence capitalised words in `text` that never appear in `source`.

    A cheap guard against invented facts (the plan's misinformation risk). It cannot see
    proper nouns at the start of a sentence, so human review stays the real backstop.
    """
    known = set(_words(source))
    known_numbers = {re.sub(r"\D", "", n) for n in re.findall(r"\d[\d,.]*", source)}
    found: list[str] = []
    for number in re.findall(r"\d[\d,.]*", text):
        if re.sub(r"\D", "", number) not in known_numbers:
            found.append(number.rstrip(",."))
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        for token in sentence.split()[1:]:
            word = re.sub(r"[^\w']", "", token)
            if word[:1].isupper() and word.lower() not in _NOT_NAMES and word.lower() not in known:
                found.append(word)
    return list(dict.fromkeys(found))


def system_prompt(cfg: Config) -> str:
    template = (PROMPT_DIR / "plan_system.md").read_text()
    return template.format(
        max_run=cfg.settings.analysis.max_copied_run + 1, wps=cfg.settings.analysis.words_per_second,
    )


def user_prompt(
    title: str, creator: str | None, description: str, candidates: list[Candidate], cfg: Config
) -> str:
    lines = [
        f"Source video title: {title}",
        f"Source creator: {creator or 'unknown'}",
    ]
    if description.strip():
        lines.append(f"Source description (excerpt): {description.strip()[:400]}")
    lines.append("\nCandidate moments (ranked by loudness, speech and cuts; pick ONE by id):")
    for c in candidates:
        said = c.text.strip()[:500] or "(no speech in this moment)"
        flags = []
        if c.peak_lufs is not None:
            flags.append(f"peak loudness {c.peak_lufs:.0f} LUFS")
        if c.starts_on_cut:
            flags.append("starts on a scene cut")
        if c.cuts_inside:
            flags.append(f"{c.cuts_inside} cut(s) inside")
        lo, hi = word_budget(c.duration, cfg)
        lines.append(
            f'[{c.id}] {c.start:.1f}s to {c.end:.1f}s ({c.duration:.1f}s; {", ".join(flags) or "quiet"}; '
            f'hook+script must be {lo}-{hi} words)\n    said: "{said}"'
        )
    lines.append("\nChoose the moment with the strongest visual evidence for a take, then write the JSON.")
    return "\n".join(lines)


def check_draft(
    draft: PlanDraft, candidates: list[Candidate], source_text: str, cfg: Config, history: list[str] | None = None,
) -> list[str]:
    """Problems with a schema-valid draft, phrased as instructions back to the model."""
    problems: list[str] = []
    cand = next((c for c in candidates if c.id == draft.candidate), None)
    if cand is None:
        return [f"candidate must be one of {[c.id for c in candidates]}, got {draft.candidate}"]
    n = len(_words(f"{draft.hook} {draft.script}"))
    lo, hi = word_budget(cand.duration, cfg)
    if n > hi:
        problems.append(f"hook+script is {n} words; cut it to at most {hi} words so it fits {cand.duration:.0f} seconds")
    elif n < lo:
        problems.append(f"hook+script is only {n} words; write at least {lo} words")
    if len(_words(draft.hook)) > 14:
        problems.append("hook must be 12 words or fewer")
    run = longest_shared_run(f"{draft.hook} {draft.script}", source_text)
    if run > cfg.settings.analysis.max_copied_run:
        problems.append(
            f"{run} consecutive words are copied from the source; rewrite in your own words, "
            "add your own take instead of repeating what is said"
        )
    g = cfg.settings.guards
    voiceover = f"{draft.hook} {draft.script}"
    if (msg := similarity_problem(voiceover, history or [], g.similarity_threshold, g.opening_words, g.opening_window)):
        problems.append(msg)
    extra = ungrounded_terms(f"{draft.hook} {draft.script}", source_text)
    if extra:
        problems.append(
            f"these names or numbers do not appear in the source: {', '.join(extra)}. "
            "Remove them; only use facts that are in the source material"
        )
    return problems


def make_plan(
    *,
    title: str,
    creator: str | None,
    description: str,
    candidates: list[Candidate],
    transcript_text: str,
    llm: LLMFn,
    cfg: Config,
    asset_id: int,
    topic_id: int | None = None,
    style_id: str | None = None,
    allow_sensitive: bool = False,
    history: list[str] | None = None,
) -> ClipPlan:
    """Ask the LLM for a plan, validate it, and return an unsaved ClipPlan row."""
    if not candidates:
        raise PlanError("no candidate windows: the source is too short or has no usable audio")

    # Keyword guard before spending an LLM call: titles and the shortlisted text only.
    hit = find_sensitive(" ".join([title, *(c.text for c in candidates)]), cfg)
    if hit and not allow_sensitive:
        raise SensitiveTopicError(sensitive_message(hit))

    system = system_prompt(cfg)
    base_user = user_prompt(title, creator, description, candidates, cfg)
    source_text = f"{title} {description} {transcript_text}"

    user, problems = base_user, []
    for attempt in range(1, cfg.settings.llm.max_attempts + 1):
        raw = llm(system, user)
        try:
            draft = PlanDraft.model_validate(parse_json_object(raw))
            problems = check_draft(draft, candidates, source_text, cfg, history)
        except (ValueError, ValidationError) as exc:
            problems = [_describe(exc)]
            draft = None
        if draft is not None and not problems:
            break
        user = (
            base_user
            + "\n\nYour previous reply was rejected for these reasons. Fix every one and reply with the full JSON again:\n- "
            + "\n- ".join(problems)
        )
    else:
        raise PlanError(f"no valid plan after {cfg.settings.llm.max_attempts} attempts. Last problems: {'; '.join(problems)}")

    if draft.sensitive and not allow_sensitive:
        raise SensitiveTopicError(draft.sensitive_reason or "the model flagged this moment as a sensitive topic (guard 7)")
    final = find_sensitive(f"{draft.title} {draft.hook} {draft.script}", cfg)
    if final and not allow_sensitive:
        raise SensitiveTopicError(f"the written script {sensitive_message(final)}")

    chosen = next(c for c in candidates if c.id == draft.candidate)
    return ClipPlan(
        topic_id=topic_id,
        mode="single",
        hook=draft.hook,
        script=draft.script,
        on_screen_text=draft.on_screen_text,
        segments=[Segment(asset_id=asset_id, start=chosen.start, end=chosen.end).model_dump()],
        title=draft.title,
        description=draft.description,
        hashtags=draft.hashtags,
        style_id=style_id,
    )


def _describe(exc: Exception) -> str:
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
    return str(exc)
