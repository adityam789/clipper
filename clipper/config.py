"""Paths, settings.yaml and styles.yaml loading.

The repo root is found in this order: $CLIPPER_HOME, the folder that holds this
package if it has a config/ dir (editable install), else the current directory.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, Field


def find_root() -> Path:
    env = os.environ.get("CLIPPER_HOME")
    if env:
        return Path(env).expanduser().resolve()
    pkg_parent = Path(__file__).resolve().parent.parent
    if (pkg_parent / "config").is_dir():
        return pkg_parent
    return Path.cwd()


class Paths(BaseModel):
    root: Path

    @property
    def config(self) -> Path:
        return self.root / "config"

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def raw(self) -> Path:
        return self.data / "raw"

    @property
    def work(self) -> Path:
        return self.data / "work"

    @property
    def out(self) -> Path:
        return self.data / "out"

    @property
    def db(self) -> Path:
        return self.data / "clipper.db"

    @property
    def fonts(self) -> Path:
        return self.root / "assets" / "fonts"


class LLMSettings(BaseModel):
    provider: str = "ollama"  # gemini | groq | ollama
    models: dict[str, str] = Field(
        default_factory=lambda: {
            "gemini": "gemini-2.5-flash",
            "groq": "llama-3.3-70b-versatile",
            "ollama": "qwen2.5:7b-instruct",
        }
    )
    timeout_s: float = 180.0
    max_attempts: int = 3  # first try + retries with validation feedback


class VoiceSettings(BaseModel):
    provider: str = "edge"  # edge (default); kokoro and piper come later
    default_voice: str = "en-US-AndrewNeural"
    rate: str = "+0%"


class RenderSettings(BaseModel):
    width: int = 1080
    height: int = 1920
    fps: int = 30
    crop_mode: str = "center"  # center | face
    source_audio_level: float = 0.15  # ducked source audio, about 15%
    voice_delay_s: float = 0.25
    tail_s: float = 0.5  # silence after the voiceover ends
    crf: int = 20
    # Originality guard 3: third-party footage stays short.
    max_source_seconds: float = 10.0


class AnalysisSettings(BaseModel):
    whisper_model: str = "base"
    whisper_compute_type: str = "int8"
    scene_threshold: float = 27.0
    window_min_s: float = 5.0
    window_max_s: float = 10.0
    window_target_s: float = 8.0
    candidates: int = 6
    words_per_second: float = 2.7  # measured edge-tts rate, used to size scripts
    max_copied_run: int = 5  # originality guard 1: longest word run allowed from the source


class DownloadSettings(BaseModel):
    max_height: int = 1080
    max_minutes: float = 20.0


class GatherSettings(BaseModel):
    # Originality guard 3, per license: the most third-party footage one clip may borrow from one asset.
    # The render cap (render.max_source_seconds) still applies on top; the smaller number wins.
    seconds_by_license: dict[str, float] = Field(
        default_factory=lambda: {
            "cc-by": 10.0, "pd": 10.0, "pexels": 10.0, "pixabay": 10.0, "local": 10.0,
            "standard": 5.0,  # default YouTube license: keep it to a brief, transformed excerpt
            "unknown": 3.0,
        }
    )
    max_total_source_s: float = 12.0  # all third-party seconds in one clip, summed (montage, M6)
    article_chars: int = 8000  # kept per article; it is writer context, never republished
    articles_per_topic: int = 3
    cc_results: int = 5  # YouTube Creative Commons search hits to consider (costs 101 quota units)
    cc_download: int = 1  # how many of them to download
    stock_results: int = 3  # per stock provider
    stock_download: int = 2  # stock clips to download per topic
    timeout_s: float = 20.0


class MontageSettings(BaseModel):
    min_shots: int = 3
    max_shots: int = 5
    min_shot_s: float = 0.9  # shorter shots read as flicker
    cut_lead_s: float = 0.08  # each cut lands this much before its sentence is spoken
    card_chars: int = 28  # on-screen text card limit


class GuardSettings(BaseModel):
    """Originality guards 4, 5 and 7 (see clipper/guards.py)."""

    rotate_styles: bool = True  # guard 4: least recently used style when none is chosen
    similarity_window: int = 50  # guard 5: compare a new script with this many recent clips
    similarity_threshold: float = 0.5  # cosine of content words and word pairs; higher is looser
    opening_words: int = 3  # a new script may not open like one of the last `opening_window` clips
    opening_window: int = 10
    daily_cap: int = 5  # guard 5: clips made per rolling 24 hours (YouTube allows about 6 uploads a day)


class YouTubeSettings(BaseModel):
    privacy: str = "private"  # private | unlisted | public. Start private: look at it in YouTube Studio first.
    category_id: str = "28"  # 28 = Science & Technology
    synthetic_media: bool = False  # YouTube's altered/synthetic box (guard 8): true only if AI visuals depict real events
    made_for_kids: bool = False
    max_uploads_per_day: int = 5  # an upload costs 1,600 of 10,000 daily quota units, so 6 is the ceiling


class PublishSettings(BaseModel):
    youtube: YouTubeSettings = Field(default_factory=YouTubeSettings)


class Settings(BaseModel):
    llm: LLMSettings = Field(default_factory=LLMSettings)
    voice: VoiceSettings = Field(default_factory=VoiceSettings)
    render: RenderSettings = Field(default_factory=RenderSettings)
    analysis: AnalysisSettings = Field(default_factory=AnalysisSettings)
    download: DownloadSettings = Field(default_factory=DownloadSettings)
    gather: GatherSettings = Field(default_factory=GatherSettings)
    montage: MontageSettings = Field(default_factory=MontageSettings)
    guards: GuardSettings = Field(default_factory=GuardSettings)
    publish: PublishSettings = Field(default_factory=PublishSettings)


class Style(BaseModel):
    """One caption/title look. Rotated per clip (clipper/guards.py `pick_style`)."""

    id: str
    font: str = "Arial Black"
    font_size: int = 86
    title_font_size: int = 64
    text_color: str = "#FFFFFF"  # words not yet spoken
    highlight_color: str = "#FFD400"  # the word being spoken
    outline_color: str = "#000000"
    outline: int = 7
    caption_margin_v: int = 520  # px from the bottom
    words_per_caption: int = 3
    voice: str | None = None  # overrides voice.default_voice
    uppercase: bool = True
    bold: bool = False


class Niche(BaseModel):
    id: str
    subreddits: list[str] = Field(default_factory=list)
    rss: list[str] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)


class SourceToggles(BaseModel):
    hn: bool = True
    wikipedia: bool = True
    youtube: bool = True
    reddit: bool = True


class Config(BaseModel):
    paths: Paths
    settings: Settings
    styles: list[Style]
    blocklist: list[str] = Field(default_factory=list)  # sensitive-topic phrases, all categories (guard 7)
    blocklist_categories: dict[str, list[str]] = Field(default_factory=dict)  # category -> phrases
    niches: list[Niche] = Field(default_factory=list)
    sources: SourceToggles = Field(default_factory=SourceToggles)

    def style(self, style_id: str | None = None) -> Style:
        if style_id is None:
            return self.styles[0]
        for s in self.styles:
            if s.id == style_id:
                return s
        known = ", ".join(s.id for s in self.styles)
        raise KeyError(f"Unknown style '{style_id}'. Known styles: {known}")


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text()) or {}
    if not isinstance(data, dict):
        raise ValueError(f"{path} must contain a YAML mapping at the top level")
    return data


def load_config(root: Path | None = None) -> Config:
    root = (root or find_root()).resolve()
    paths = Paths(root=root)
    load_dotenv(root / ".env")  # keys live in .env, never in YAML
    settings = Settings.model_validate(_read_yaml(paths.config / "settings.yaml"))
    raw_styles = _read_yaml(paths.config / "styles.yaml").get("styles") or [{"id": "default"}]
    styles = [Style.model_validate(s) for s in raw_styles]
    niche_file = _read_yaml(paths.config / "niches.yaml")
    raw_block = niche_file.get("blocklist") or []
    if isinstance(raw_block, dict):  # category -> phrases
        categories = {str(k): [str(b).lower() for b in v or []] for k, v in raw_block.items()}
    else:  # a plain list, the pre-M7 format
        categories = {"other": [str(b).lower() for b in raw_block]}
    blocklist = [b for phrases in categories.values() for b in phrases]
    niches = [Niche(id=name, **(body or {})) for name, body in (niche_file.get("niches") or {}).items()]
    sources = SourceToggles.model_validate(niche_file.get("sources") or {})
    return Config(paths=paths, settings=settings, styles=styles, blocklist=blocklist, blocklist_categories=categories, niches=niches, sources=sources)


@lru_cache(maxsize=1)
def get_config() -> Config:
    return load_config()
