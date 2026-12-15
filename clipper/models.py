"""SQLModel tables (PLAN.md "Core records") plus small typed helpers."""

from __future__ import annotations

from datetime import date, datetime, timezone

from pydantic import BaseModel
from sqlalchemy import JSON, Column
from sqlmodel import Field, SQLModel


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Segment(BaseModel):
    """A slice of one source asset, stored inside ClipPlan.segments."""

    asset_id: int
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start


class Topic(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    title: str
    niche: str | None = None
    sources: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    score: float = 0.0
    first_seen: datetime = Field(default_factory=utcnow)
    status: str = "new"  # new | approved | skipped | used


class Asset(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    topic_id: int | None = Field(default=None, foreign_key="topic.id")
    kind: str  # article | video | stock
    url: str | None = None
    license: str = "unknown"  # cc-by | standard | pexels | pixabay | pd | local | unknown
    creator: str | None = None
    title: str | None = None
    description: str | None = None  # source description, context for the writer
    local_path: str | None = None
    duration: float | None = None


class ClipPlan(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    topic_id: int | None = Field(default=None, foreign_key="topic.id")
    mode: str = "single"  # single | montage | text_stock
    hook: str
    script: str
    on_screen_text: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    segments: list[dict] = Field(default_factory=list, sa_column=Column(JSON))
    title: str
    description: str = ""
    hashtags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    style_id: str | None = None
    created_at: datetime = Field(default_factory=utcnow)

    @property
    def voiceover(self) -> str:
        """What the narrator says: the hook, then the take."""
        return f"{self.hook.strip()} {self.script.strip()}".strip()

    def parsed_segments(self) -> list[Segment]:
        return [Segment.model_validate(s) for s in self.segments]


class Clip(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    plan_id: int = Field(foreign_key="clipplan.id")
    path: str
    duration: float
    review_status: str = "pending"  # pending | approved | rejected (human review, guard 6)
    reviewer_note: str | None = None
    created_at: datetime = Field(default_factory=utcnow)


class Upload(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    clip_id: int = Field(foreign_key="clip.id")
    platform: str  # youtube | instagram
    platform_id: str | None = None
    posted_at: datetime | None = None


class Metric(SQLModel, table=True):
    id: int | None = Field(default=None, primary_key=True)
    upload_id: int = Field(foreign_key="upload.id")
    day: date
    views: int = 0
    avg_view_pct: float | None = None
    likes: int = 0
    subs_gained: int = 0
