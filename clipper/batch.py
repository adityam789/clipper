"""`clipper run`: trends through render for the top N topics, one topic at a time.

A topic that cannot be made (sensitive, no footage, the writer fails) is reported and skipped;
the batch carries on. It stops early when the daily cap is reached. Nothing is posted: every
clip waits for `clipper review`.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from clipper import guards, pipeline
from clipper.config import Config
from clipper.models import Asset, Topic
from clipper.trends.radar import run_radar
from clipper.write.planner import SensitiveTopicError


@dataclass
class Outcome:
    topic_id: int
    title: str
    result: str  # rendered | skipped | failed
    detail: str = ""
    clip_id: int | None = None


def _set_status(engine: Engine, topic_id: int, status: str) -> None:
    with Session(engine) as s:
        topic = s.get(Topic, topic_id)
        topic.status = status
        s.add(topic)
        s.commit()


def run_batch(
    cfg: Config, engine: Engine, llm, *, top: int = 3, days: float = 2, niche: str | None = None,
    say: Callable[[str], None] = lambda msg: None, allow_similar: bool = False,
    radar=run_radar, gather=pipeline.gather_topic, plan=pipeline.plan_topic, render=pipeline.render_plan,
    fresh_trends: bool = True, max_tries: int | None = None,
) -> tuple[list[Outcome], list[str]]:
    """Returns (outcome per topic tried, warnings). Stops after `top` clips or when topics run out.

    Topic status afterwards: `used` when a clip was made, `skipped` for permanent problems
    (sensitive, no usable footage), unchanged (`new`) for transient ones so a later run retries.
    """
    from edge_tts.exceptions import EdgeTTSException

    from clipper.gather.rules import ThirdPartyLimit
    from clipper.media import FFmpegError
    from clipper.write.llm import LLMError
    from clipper.write.planner import PlanError

    warnings: list[str] = []
    if fresh_trends:
        say(f"trends: last {days:g} day(s)")
        result = radar(cfg, engine, days=days, niche=niche, limit=max(20, top * 5), save=True)
        warnings += result.warnings
    with Session(engine) as s:
        candidates = [(t.id, t.title) for t in s.exec(select(Topic).where(Topic.status == "new").order_by(Topic.score.desc())).all()]
    outcomes: list[Outcome] = []
    made = 0
    for topic_id, title in candidates[: max_tries or top * 3]:
        if made >= top:
            break
        try:
            guards.check_daily_cap(cfg, engine)
        except guards.DailyCapReached as exc:
            warnings.append(f"stopped: {exc}")
            break
        say(f"[{made + 1}/{top}] topic {topic_id}: {title}")
        outcome = Outcome(topic_id, title, "failed")
        try:
            say("  gather")
            report = gather(cfg, engine, topic_id)
            warnings += [f"topic {topic_id}: {w}" for w in report.warnings]
            say("  write")
            p = plan(cfg, engine, topic_id, llm, allow_similar=allow_similar)
            say("  render")
            clip, _ = render(cfg, engine, p.id)
            outcome = Outcome(topic_id, title, "rendered", f"plan {p.id}, {p.mode}", clip.id)
            _set_status(engine, topic_id, "used")
            made += 1
        except guards.DailyCapReached as exc:
            warnings.append(f"stopped: {exc}")
            break
        except SensitiveTopicError as exc:
            outcome = Outcome(topic_id, title, "skipped", f"sensitive: {exc}")
            _set_status(engine, topic_id, "skipped")
        except PlanError as exc:
            no_footage = "no safely licensed footage" in str(exc) or "no assets" in str(exc)
            outcome = Outcome(topic_id, title, "skipped" if no_footage else "failed", str(exc))
            if no_footage:
                _set_status(engine, topic_id, "skipped")
        except (LLMError, ThirdPartyLimit, EdgeTTSException, FFmpegError, KeyError, FileNotFoundError, RuntimeError) as exc:
            outcome = Outcome(topic_id, title, "failed", f"{exc.__class__.__name__}: {exc}")
        outcomes.append(outcome)
        say(f"  {outcome.result}: {outcome.detail}" if outcome.detail else f"  {outcome.result}")
    return outcomes, warnings
