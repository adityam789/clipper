"""Writer for montage and text-plus-stock clips: one sentence per shot, validated like the single-clip plan.

The model writes the beats and the on-screen cards. It does not choose footage (stock clips have no
descriptions it could judge); `assign_shots` does that deterministically and within the license caps.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import BaseModel, Field, ValidationError, field_validator

from clipper.analyze.scenes import Scene
from clipper.config import Config
from clipper.guards import find_sensitive, sensitive_message
from clipper.gather.rules import source_cap
from clipper.models import Asset, ClipPlan, Segment
from clipper.write.llm import LLMFn, parse_json_object
from clipper.write.similarity import similarity_problem
from clipper.write.planner import (
    PROMPT_DIR, PlanError, SensitiveTopicError, _describe, _words, longest_shared_run, ungrounded_terms, word_budget,
)


class Shot(BaseModel):
    say: str = Field(min_length=3)
    text: str = ""

    @field_validator("say", "text", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v


class MontageDraft(BaseModel):
    reason: str = ""
    shots: list[Shot] = Field(min_length=1, max_length=8)
    title: str = Field(min_length=3, max_length=70)
    description: str = Field(default="", max_length=400)
    hashtags: list[str] = Field(default_factory=list, max_length=8)
    sensitive: bool = False
    sensitive_reason: str = ""

    @field_validator("title", "description", mode="before")
    @classmethod
    def _strip(cls, v):
        return v.strip() if isinstance(v, str) else v

    @field_validator("hashtags", mode="after")
    @classmethod
    def _tags(cls, v: list[str]) -> list[str]:
        cleaned = ["#" + re.sub(r"\W+", "", t.lstrip("#")) for t in v if isinstance(t, str)]
        return [t for t in cleaned if len(t) > 1]


def narration_budget(cfg: Config) -> tuple[int, int]:
    return word_budget(cfg.settings.analysis.window_target_s, cfg)


def system_prompt(cfg: Config) -> str:
    lo, hi = narration_budget(cfg)
    m = cfg.settings.montage
    return (PROMPT_DIR / "montage_system.md").read_text().format(
        target_s=f"{cfg.settings.analysis.window_target_s:g}", max_run=cfg.settings.analysis.max_copied_run + 1,
        lo=lo, hi=hi, min_shots=m.min_shots, max_shots=m.max_shots, wps=cfg.settings.analysis.words_per_second,
        card_chars=m.card_chars, per_beat=max(3, hi // m.min_shots),
    )


def user_prompt(topic: str, reading: list[tuple[str, str]], footage: list[Asset]) -> str:
    lines = [f"Topic: {topic}", "", "Reading material (facts you may use; do not copy its wording):"]
    for title, text in reading:
        lines.append(f"--- {title}\n{text.strip()[:1500]}")
    if not reading:
        lines.append("(none gathered: use only what the topic line itself says)")
    lines.append("\nFootage available (for context only; the shots are assigned for you): "
                 + "; ".join(sorted({a.title or a.kind for a in footage}))[:300])
    lines.append("\nWrite the JSON.")
    return "\n".join(lines)


def check_montage(
    draft: MontageDraft, source_text: str, cfg: Config, max_shots: int, history: list[str] | None = None,
) -> list[str]:
    m = cfg.settings.montage
    problems: list[str] = []
    n_shots = len(draft.shots)
    if not m.min_shots <= n_shots <= max_shots:
        problems.append(f"write between {m.min_shots} and {max_shots} beats; you wrote {n_shots}")
    for i, shot in enumerate(draft.shots, start=1):
        if len(re.findall(r"[.!?]+(?=\s|$)", shot.say)) != 1 or not re.search(r"[.!?][\"')”’]*$", shot.say):
            problems.append(
                f"beat {i} must be exactly one sentence (a complete one) ending in . ! or ?, with no extra words after it "
                f"(got: \"{shot.say[:80]}\"). Merge or drop the extra sentence, or move a fragment to \"text\""
            )
        if len(shot.text) > m.card_chars:
            problems.append(f"beat {i} card text is {len(shot.text)} characters; keep it to {m.card_chars} or fewer")
    narration = " ".join(s.say for s in draft.shots)
    n = len(_words(narration))
    lo, hi = narration_budget(cfg)
    if n > hi:
        per = ", ".join(f"beat {i}: {len(_words(sh.say))}" for i, sh in enumerate(draft.shots, start=1))
        problems.append(f"the narration is {n} words ({per}); cut it to at most {hi}, which means removing {n - hi} word(s)")
    elif n < lo:
        problems.append(f"the narration is only {n} words; write at least {lo}, which means adding {lo - n} word(s)")
    if draft.shots and len(_words(draft.shots[0].say)) > 14:
        problems.append("beat 1 (the hook) must be 12 words or fewer")
    run = longest_shared_run(narration, source_text)
    if run > cfg.settings.analysis.max_copied_run:
        problems.append(f"{run} consecutive words are copied from the reading material; rewrite them in your own words")
    g = cfg.settings.guards
    if (msg := similarity_problem(narration, history or [], g.similarity_threshold, g.opening_words, g.opening_window)):
        problems.append(msg)
    extra = ungrounded_terms(narration, source_text)
    if extra:
        problems.append(
            f"these names or numbers do not appear in the reading material: {', '.join(extra)}. "
            "Remove them; only use facts that are in the material"
        )
    return problems


# --- footage assignment ---------------------------------------------------------------------

def window_starts(
    scenes: list[Scene], duration: float, need: float, n: int, blocked: list[tuple[float, float]] | None = None,
) -> list[float]:
    """Up to n start times for `need`-second windows in one asset, steadiest scenes first, never overlapping.

    In videos longer than 30s the intro and outro are skipped: they hold title cards and end slates,
    which make poor B-roll. Short stock clips are used whole. `blocked` ranges (detected slates) are avoided.
    """
    blocked = blocked or []
    lo, hi = (min(3.0, 0.05 * duration), duration - min(10.0, 0.12 * duration)) if duration > 30 else (0.0, duration)
    taken: list[float] = []

    def free(t: float) -> bool:
        end = t + min(need, duration)
        return (lo - 1e-6 <= t and end <= hi + 1e-6 and all(abs(t - u) >= need for u in taken)
                and all(end <= b0 or t >= b1 for b0, b1 in blocked))

    for sc in sorted(scenes, key=lambda s: s.end - s.start, reverse=True):
        t = max(sc.start + (0.2 if sc.start > 0 else 0.0), lo)
        if min(sc.end, hi) - t >= need * 0.8 and free(t):
            taken.append(t)
        if len(taken) == n:
            break
    t = lo
    while len(taken) < n and t + min(need, duration) <= hi + 1e-6:
        if free(t):
            taken.append(t)
        t += need + 0.25
    return taken or [lo]


def assign_shots(
    cfg: Config, footage: list[Asset], durations: list[float], scenes: dict[int, list[Scene]],
    blocked: dict[int, list[tuple[float, float]]] | None = None,
) -> list[Segment]:
    """Give every beat a footage window. Licensed video leads, stock follows; each asset stays within its cap."""
    if not footage:
        raise PlanError("no footage to cut: gather some first (clipper gather) or check the license filter")
    order = [a for a in sorted(footage, key=lambda a: (a.kind == "stock", a.id or 0)) if (a.duration or durations[0]) >= 0.5]
    if not order:
        raise PlanError("no usable footage: every gathered clip is shorter than half a second")
    owner = [order[i % len(order)] for i in range(len(durations))]  # round robin: licensed video leads, stock follows
    take = [min(d, o.duration or d) for d, o in zip(durations, owner)]
    for a in order:  # an asset's shots share its license allowance; scale them down together, never starve one
        mine = [i for i, o in enumerate(owner) if o.id == a.id]
        total, cap = sum(take[i] for i in mine), source_cap(cfg, a.license)
        if total > cap:
            for i in mine:
                take[i] *= cap / total
    if min(take) < 0.5:
        raise PlanError(
            f"the license caps leave a shot with under half a second of footage ({len(durations)} shots). "
            "Gather more assets, use fewer shots, or raise gather.seconds_by_license on purpose"
        )
    used: dict[int, list[tuple[float, float]]] = {a.id: [] for a in order}
    segments: list[Segment] = []
    for i, asset in enumerate(owner):
        length = asset.duration or take[i]
        starts = window_starts(scenes.get(asset.id, []), length, take[i], 6, (blocked or {}).get(asset.id))
        # prefer a window that does not overlap one already used; a short clip may have to repeat itself
        start = next((t for t in starts if all(t >= e or t + take[i] <= b for b, e in used[asset.id])), starts[0])
        used[asset.id].append((start, start + take[i]))
        segments.append(Segment(asset_id=asset.id, start=round(start, 2), end=round(start + take[i], 2)))
    return segments


def make_montage_plan(
    *, topic_title: str, reading: list[tuple[str, str]], footage: list[Asset], scenes: dict[int, list[Scene]],
    llm: LLMFn, cfg: Config, mode: str, topic_id: int | None, style_id: str | None = None, allow_sensitive: bool = False,
    blocked: dict[int, list[tuple[float, float]]] | None = None, history: list[str] | None = None,
) -> ClipPlan:
    hit = find_sensitive(" ".join([topic_title, *(t for t, _ in reading)]), cfg)
    if hit and not allow_sensitive:
        raise SensitiveTopicError(sensitive_message(hit))

    max_shots = min(cfg.settings.montage.max_shots, 2 * len(footage) + 3)
    system = system_prompt(cfg)
    base_user = user_prompt(topic_title, reading, footage)
    source_text = " ".join([topic_title, *(f"{t} {x}" for t, x in reading), *(a.title or "" for a in footage)])

    user, problems, draft = base_user, [], None
    for _ in range(cfg.settings.llm.max_attempts):
        raw = llm(system, user)
        try:
            draft = MontageDraft.model_validate(parse_json_object(raw))
            problems = check_montage(draft, source_text, cfg, max_shots, history)
        except (ValueError, ValidationError) as exc:
            problems, draft = [_describe(exc)], None
        if draft is not None and not problems:
            break
        user = (base_user + "\n\nYour previous reply was rejected for these reasons. Fix every one and reply with the full JSON again:\n- "
                + "\n- ".join(problems))
    else:
        raise PlanError(f"no valid montage plan after {cfg.settings.llm.max_attempts} attempts. Last problems: {'; '.join(problems)}")
    if draft.sensitive and not allow_sensitive:
        raise SensitiveTopicError(draft.sensitive_reason or "the model flagged this topic as sensitive (guard 7)")
    final = find_sensitive(" ".join([draft.title, *(s.say for s in draft.shots)]), cfg)
    if final and not allow_sensitive:
        raise SensitiveTopicError(f"the written script {sensitive_message(final)}")

    wps = cfg.settings.analysis.words_per_second
    r = cfg.settings.render
    durations = [max(len(_words(s.say)) / wps + (r.voice_delay_s if i == 0 else 0.0), cfg.settings.montage.min_shot_s)
                 for i, s in enumerate(draft.shots)]
    durations[-1] += r.tail_s
    segments = assign_shots(cfg, footage, durations, scenes, blocked)
    return ClipPlan(
        topic_id=topic_id, mode=mode, hook=draft.shots[0].say, script=" ".join(s.say for s in draft.shots[1:]),
        on_screen_text=[s.text for s in draft.shots], segments=[s.model_dump() for s in segments],
        title=draft.title, description=draft.description, hashtags=draft.hashtags, style_id=style_id,
    )
