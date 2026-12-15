"""Stage orchestration for `clipper make`. Each function is one rerunnable stage.

gather -> analyze -> plan -> render, with every artifact in the one SQLite DB and data/.
"""

from __future__ import annotations

import os
import re
from datetime import date
from pathlib import Path

import httpx
from pydantic import BaseModel
from sqlalchemy.engine import Engine
from sqlmodel import Session, select

from clipper import guards
from clipper.analyze.candidates import Candidate, build_candidates
from clipper.analyze.loudness import loudness_profile
from clipper.analyze.frames import slate_ranges
from clipper.analyze.scenes import detect_scenes
from clipper.analyze.transcribe import Transcript, transcribe
from clipper.config import Config
from clipper.db import session_scope
from clipper.edit.compose import RenderResult, RenderSpec, render_clip
from clipper.edit.montage import MontageSpec, ShotSpec, render_montage
from clipper.gather import GatherError
from clipper.gather.articles import fetch_article, is_article_url
from clipper.gather.license import PREFERRED, credit_line
from clipper.gather.rules import check_pieces, source_cap
from clipper.gather.stock import download_stock, search_pexels, search_pixabay
from clipper.gather.video import fetch_video, search_cc_videos
from clipper.media import probe
from clipper.models import Asset, Clip, ClipPlan, Topic
from clipper.voice import Synthesizer
from clipper.write.llm import LLMFn
from clipper.write.montage import make_montage_plan
from clipper.write.planner import PlanError, make_plan


class Analysis(BaseModel):
    transcript: Transcript
    candidates: list[Candidate]
    duration: float


def work_dir(cfg: Config, asset_id: int) -> Path:
    return cfg.paths.work / f"asset-{asset_id}"


# --- stage 3: gather -----------------------------------------------------------------

def gather_url(cfg: Config, engine: Engine, url: str) -> Asset:
    """Download a video and record it (with license) as an Asset under a new Topic.

    Running it again for the same URL reuses the existing Asset instead of duplicating rows.
    """
    video = fetch_video(url, cfg.paths.raw, cfg.settings.download)
    with session_scope(engine) as s:
        found = s.exec(select(Asset).where(Asset.url == video.url)).first()
        if found:
            return found
        topic = Topic(title=video.title, sources=[video.url])
        s.add(topic)
        s.flush()
        asset = Asset(
            topic_id=topic.id, kind="video", url=video.url, license=video.license, creator=video.creator,
            title=video.title, description=video.description, local_path=str(video.path), duration=video.duration,
        )
        s.add(asset)
        s.flush()
    return asset


def gather_local(cfg: Config, engine: Engine, path: Path, *, creator: str, license_code: str, title: str | None) -> Asset:
    """Register a video file you already have. A creator credit is mandatory (guard 3)."""
    info = probe(path)
    name = title or path.stem.replace("_", " ").replace("-", " ")
    with session_scope(engine) as s:
        topic = Topic(title=name, sources=[str(path)])
        s.add(topic)
        s.flush()
        asset = Asset(
            topic_id=topic.id, kind="video", url=None, license=license_code, creator=creator, title=name,
            local_path=str(path.resolve()), duration=info.duration,
        )
        s.add(asset)
        s.flush()
    return asset


class GatherReport(BaseModel):
    assets: list[Asset] = []
    warnings: list[str] = []
    query: str = ""


HEADLINE_FILLER = frozenset(
    "official officially reveals revealed reveal unveils unveiled announces announced says said first new latest "
    "images image photos photo report reports update breaking exclusive watch video trailer launches launched "
    "hits hit record gets ends talks".split()
)


def topic_query(title: str, limit: int = 6) -> str:
    """Search words for a topic. Names make the best search terms, so capitalized words lead when a headline has
    several; otherwise its significant words, in order. Headline filler ("official", "reveals") is dropped."""
    from clipper.trends.score import tokens

    keep = tokens(title) - HEADLINE_FILLER
    words = [w for w in re.findall(r"[A-Za-z0-9]+", title) if w.lower() in keep]
    names = [w for w in words if w[0].isupper() and w.lower() not in ("the",)]
    chosen = names if len(names) >= 3 else words
    return " ".join(list(dict.fromkeys(w.lower() for w in chosen))[:limit])


def on_topic(title: str, topic_title: str) -> bool:
    """A search hit counts as on-topic when its title shares a significant word with the topic."""
    from clipper.trends.score import tokens

    return bool((tokens(title) - HEADLINE_FILLER) & (tokens(topic_title) - HEADLINE_FILLER))


def make_client(timeout: float) -> httpx.Client:
    return httpx.Client(timeout=timeout)


def _record(engine: Engine, asset: Asset) -> Asset:
    """Insert `asset` unless the same url is already stored for that topic; return the stored row."""
    with session_scope(engine) as s:
        found = None
        if asset.url:
            found = s.exec(select(Asset).where(Asset.url == asset.url, Asset.topic_id == asset.topic_id)).first()
        if found:
            return found
        s.add(asset)
        s.flush()
    return asset


def gather_topic(
    cfg: Config, engine: Engine, topic_id: int, *, query: str | None = None, extra_urls: list[str] | None = None,
    articles: bool = True, video: bool = True, stock: bool = True, client: httpx.Client | None = None,
    fetch_video_fn=None,
) -> GatherReport:
    """Collect everything the later stages may use for one topic, each asset with its license.

    Articles are writer context (license 'reference', never republished). Videos prefer Creative Commons.
    Stock is Pexels/Pixabay. A source that fails or has no key becomes a warning; the rest still run.
    """
    g = cfg.settings.gather
    with Session(engine) as s:
        topic = s.get(Topic, topic_id)
        if topic is None:
            raise KeyError(f"no Topic with id {topic_id}. Run `clipper trends` first, then pick an id from `clipper topics`.")
        title, urls = topic.title, list(topic.sources or [])
    query = query or topic_query(title)
    report = GatherReport(query=query)
    own_client = client is None
    client = client or make_client(g.timeout_s)
    fetch_video_fn = fetch_video_fn or fetch_video  # looked up now so tests can swap the downloader
    folder = cfg.paths.raw / f"topic-{topic_id}"

    def attempt(label: str, fn):
        try:
            return fn()
        except GatherError as exc:
            report.warnings.append(str(exc))
        except Exception as exc:  # yt-dlp and friends raise many types; one bad source must not stop the rest
            report.warnings.append(f"{label}: {exc.__class__.__name__}: {exc}")
        return None

    try:
        if articles:
            got = 0
            candidates = [u for u in [*(extra_urls or []), *urls] if is_article_url(u)]
            for url in dict.fromkeys(candidates):
                if got >= g.articles_per_topic:
                    break
                art = attempt(f"article {url}", lambda u=url: fetch_article(u, client, g.article_chars))
                if art is None:
                    continue
                path = folder / "articles" / f"article-{got + 1}.txt"
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(f"{art.title}\n{art.url}\n\n{art.text}\n", encoding="utf-8")
                report.assets.append(_record(engine, Asset(
                    topic_id=topic_id, kind="article", url=art.url, license="reference", creator=art.author or art.site,
                    title=art.title, description=art.text[:600], local_path=str(path), duration=None,
                )))
                got += 1
            if got == 0 and candidates:
                report.warnings.append("no article could be read for this topic")

        if video:
            key = os.environ.get("YT_API_KEY")
            if not key:
                report.warnings.append("video: YT_API_KEY not set, so no Creative Commons search (add it to .env)")
            else:
                hits = attempt("youtube cc search", lambda: search_cc_videos(
                    query, key, client, limit=g.cc_results, max_minutes=cfg.settings.download.max_minutes))
                if hits:
                    relevant = [h for h in hits if on_topic(h.title, title)]
                    if len(relevant) < len(hits):
                        report.warnings.append(
                            f"video: dropped {len(hits) - len(relevant)} Creative Commons result(s) whose titles share no word with the topic"
                        )
                    hits = relevant
                if hits is not None and not hits:
                    report.warnings.append(f"video: no on-topic Creative Commons videos found for '{query}'")
                for hit in (hits or [])[: g.cc_download]:
                    src = attempt(f"download {hit.url}", lambda h=hit: fetch_video_fn(h.url, folder / "video", cfg.settings.download))
                    if src is None:
                        continue
                    report.assets.append(_record(engine, Asset(
                        topic_id=topic_id, kind="video", url=src.url, license=src.license, creator=src.creator,
                        title=src.title, description=src.description, local_path=str(src.path), duration=src.duration,
                    )))

        if stock:
            clips, searched = [], False
            for name, search, env in (("pexels", search_pexels, "PEXELS_KEY"), ("pixabay", search_pixabay, "PIXABAY_KEY")):
                key = os.environ.get(env)
                if not key:
                    report.warnings.append(f"stock: {env} not set, skipping {name} (free key, see .env.example)")
                    continue
                searched = True
                clips += attempt(f"{name} search", lambda f=search, k=key: f(query, k, client, g.stock_results)) or []
            if searched and not clips:
                report.warnings.append(f"stock: nothing found for '{query}'")
            for clip in clips[: g.stock_download]:
                path = attempt(f"{clip.provider} download", lambda c=clip: download_stock(c, folder / "stock", client))
                if path is None:
                    continue
                report.assets.append(_record(engine, Asset(
                    topic_id=topic_id, kind="stock", url=clip.page_url, license=clip.provider, creator=clip.creator,
                    title=f"{clip.provider} stock clip {clip.stock_id}", local_path=str(path), duration=clip.duration,
                )))
    finally:
        if own_client:
            client.close()
    return report


def usable_candidates(cfg: Config, asset: Asset, candidates: list[Candidate]) -> list[Candidate]:
    """Trim candidate windows to the third-party cap for the asset's license (originality guard 3)."""
    cap = source_cap(cfg, asset.license)
    return [c.model_copy(update={"end": min(c.end, c.start + cap)}) for c in candidates]


# --- stage 4: understand --------------------------------------------------------------

def analyze_asset(cfg: Config, asset: Asset, whisper_model=None) -> Analysis:
    settings = cfg.settings.analysis
    folder = work_dir(cfg, asset.id)
    media = Path(asset.local_path)
    duration = probe(media).duration
    transcript = transcribe(media, settings, cache=folder / "transcript.json", model=whisper_model)
    scenes = detect_scenes(media, settings.scene_threshold, cache=folder / "scenes.json")
    profile = loudness_profile(media)
    candidates = build_candidates(transcript, scenes, profile, duration, settings)
    return Analysis(transcript=transcript, candidates=candidates, duration=duration)


# --- stage 5: write -------------------------------------------------------------------

def plan_asset(
    cfg: Config, engine: Engine, asset: Asset, analysis: Analysis, llm: LLMFn,
    *, style_id: str | None = None, allow_sensitive: bool = False, allow_similar: bool = False,
) -> ClipPlan:
    style_id = style_id or guards.pick_style(cfg, engine)  # guard 4
    plan = make_plan(
        title=asset.title or "", creator=asset.creator, description=asset.description or "",
        candidates=usable_candidates(cfg, asset, analysis.candidates), transcript_text=analysis.transcript.text,
        llm=llm, cfg=cfg,
        asset_id=asset.id, topic_id=asset.topic_id, style_id=style_id, allow_sensitive=allow_sensitive,
        history=None if allow_similar else guards.recent_scripts(cfg, engine),  # guard 5
    )
    with session_scope(engine) as s:
        s.add(plan)
    return plan


# --- stage 5b: write a montage or text-plus-stock plan from a gathered topic -----------------

def _reading(assets: list[Asset]) -> list[tuple[str, str]]:
    """(title, text) of each gathered article. The file starts with the title and url lines."""
    out = []
    for a in assets:
        if a.kind == "article" and a.local_path and Path(a.local_path).exists():
            body = Path(a.local_path).read_text(encoding="utf-8").split("\n\n", 1)[-1]
            out.append((a.title or "article", body))
    return out


def eligible_footage(assets: list[Asset], *, stock_only: bool, include_standard: bool) -> list[Asset]:
    """Footage a montage may use: downloaded video or stock, safely licensed unless the user opts in."""
    return [
        a for a in assets
        if a.kind in ("video", "stock") and a.local_path and Path(a.local_path).exists()
        and (a.license in PREFERRED or include_standard) and (a.kind == "stock" or not stock_only)
    ]


def plan_topic(
    cfg: Config, engine: Engine, topic_id: int, llm: LLMFn, *, mode: str = "auto", style_id: str | None = None,
    allow_sensitive: bool = False, include_standard: bool = False, allow_similar: bool = False,
) -> ClipPlan:
    """Write a multi-shot plan from the assets gathered for a topic.

    mode: montage (licensed video and stock), text_stock (stock only, narration is the whole soundtrack,
    the zero-risk fallback) or auto (montage when licensed video exists, else text_stock).
    """
    if mode not in ("auto", "montage", "text_stock"):
        raise ValueError(f"mode must be auto, montage or text_stock, got '{mode}'")
    with Session(engine) as s:
        topic = s.get(Topic, topic_id)
        if topic is None:
            raise KeyError(f"no Topic with id {topic_id}")
        title = topic.title
        assets = list(s.exec(select(Asset).where(Asset.topic_id == topic_id)).all())
    if not assets:
        raise PlanError(f"topic {topic_id} has no assets yet. Run `clipper gather --topic {topic_id}` first.")

    if mode == "auto":
        has_video = any(a.kind == "video" for a in eligible_footage(assets, stock_only=False, include_standard=include_standard))
        mode = "montage" if has_video else "text_stock"
    footage = eligible_footage(assets, stock_only=(mode == "text_stock"), include_standard=include_standard)
    if not footage:
        held_back = [a for a in assets if a.kind in ("video", "stock") and a.license not in PREFERRED]
        hint = (
            " Footage under the default YouTube license was left out on purpose; pass --include-standard to use it "
            "(it gets a 5 second cap, and you need your own clearance to monetize it)." if held_back else
            " Add PEXELS_KEY or PIXABAY_KEY to .env for free stock footage, then run `clipper gather` again."
        )
        raise PlanError(f"no safely licensed footage for a {mode.replace('_', '-')} clip.{hint}")

    scenes = {a.id: detect_scenes(Path(a.local_path), cfg.settings.analysis.scene_threshold,
                                  cache=work_dir(cfg, a.id) / "scenes.json") for a in footage}
    blocked = {  # text slates (title and end cards) are poor B-roll; stock clips are used whole
        a.id: slate_ranges(Path(a.local_path), scenes[a.id], cache=work_dir(cfg, a.id) / "slates.json")
        for a in footage if a.kind == "video" and (a.duration or 0) > 30
    }
    plan = make_montage_plan(
        blocked=blocked, topic_title=title, reading=_reading(assets), footage=footage, scenes=scenes, llm=llm, cfg=cfg, mode=mode,
        topic_id=topic_id, style_id=style_id or guards.pick_style(cfg, engine), allow_sensitive=allow_sensitive,
        history=None if allow_similar else guards.recent_scripts(cfg, engine),
    )
    with session_scope(engine) as s:
        s.add(plan)
    return plan


# --- stage 6/7: voice and edit ---------------------------------------------------------

def render_plan(
    cfg: Config, engine: Engine, plan_id: int, *, synth: Synthesizer | None = None,
    voice: str | None = None, crop_mode: str | None = None, out_dir: Path | None = None, ignore_cap: bool = False,
) -> tuple[Clip, RenderResult]:
    if not ignore_cap:
        guards.check_daily_cap(cfg, engine)  # guard 5
    with Session(engine) as s:
        plan = s.get(ClipPlan, plan_id)
        if plan is None:
            raise KeyError(f"no ClipPlan with id {plan_id}")
        segments = plan.parsed_segments()
        assets = {sg.asset_id: s.get(Asset, sg.asset_id) for sg in segments}
        plan_data = plan.model_copy()
    if not segments or any(a is None or not a.local_path for a in assets.values()):
        raise KeyError(f"plan {plan_id} points at a missing asset")
    if plan_data.mode in ("montage", "text_stock"):
        return _render_multi(cfg, engine, plan_id, plan_data, segments, assets, synth, voice, crop_mode, out_dir)
    seg, asset = segments[0], assets[segments[0].asset_id]

    check_pieces(cfg, [(seg.duration, asset.license)])  # raises ThirdPartyLimit before any rendering work
    out_dir = out_dir or cfg.paths.out / date.today().isoformat()
    from clipper.cli_util import slugify

    slug = f"{slugify(plan_data.title)}-{plan_id}"
    spec = RenderSpec(
        video=Path(asset.local_path), start=seg.start, end=seg.end, script=plan_data.script, hook=plan_data.hook,
        title=plan_data.title, credit=credit_line(asset.license, asset.creator, asset.title),
        style_id=plan_data.style_id, voice=voice, crop_mode=crop_mode,
        source_cap=source_cap(cfg, asset.license),
    )
    result = render_clip(spec, cfg, out_dir / f"{slug}.mp4", cfg.paths.work / f"clip-{slug}", synth=synth)
    with session_scope(engine) as s:
        clip = Clip(plan_id=plan_id, path=str(result.path), duration=result.duration)
        s.add(clip)
    return clip, result


def _render_multi(cfg, engine, plan_id, plan, segments, assets, synth, voice, crop_mode, out_dir):
    from clipper.cli_util import slugify

    shots = [
        ShotSpec(video=Path(assets[sg.asset_id].local_path), start=sg.start, asset_id=sg.asset_id,
                 license=assets[sg.asset_id].license, creator=assets[sg.asset_id].creator, title=assets[sg.asset_id].title)
        for sg in segments
    ]
    spec = MontageSpec(
        shots=shots, hook=plan.hook, script=plan.script, on_screen_text=plan.on_screen_text, title=plan.title,
        style_id=plan.style_id, voice=voice, crop_mode=crop_mode, mode=plan.mode,
    )
    out_dir = out_dir or cfg.paths.out / date.today().isoformat()
    slug = f"{slugify(plan.title)}-{plan_id}"
    result = render_montage(spec, cfg, out_dir / f"{slug}.mp4", cfg.paths.work / f"clip-{slug}", synth=synth)
    with session_scope(engine) as s:
        clip = Clip(plan_id=plan_id, path=str(result.path), duration=result.duration)
        s.add(clip)
    return clip, result
