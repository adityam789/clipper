"""Command line entry point: `clipper --help`."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import typer

from clipper import __version__
from clipper.cli_util import slugify
from clipper.config import get_config
from clipper.db import SchemaOutOfDate, get_engine, init_db
from clipper.guards import DailyCapReached
from clipper.system import MissingDependency, ffmpeg_has_filter, require_ffmpeg

app = typer.Typer(
    help="Clipper: turn trending topics into original-commentary vertical clips.",
    no_args_is_help=True,
    add_completion=False,
)


def fail(message: str, code: int = 1) -> typer.Exit:
    typer.secho(message, fg=typer.colors.RED, err=True)
    return typer.Exit(code)


def need_ffmpeg() -> None:
    try:
        require_ffmpeg()
    except MissingDependency as exc:
        raise fail(str(exc)) from exc


def version_callback(value: bool) -> None:
    if value:
        typer.echo(f"clipper {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: bool = typer.Option(
        False, "--version", callback=version_callback, is_eager=True, help="Show version."
    ),
) -> None:
    """Clipper CLI."""


@app.command()
def doctor() -> None:
    """Check ffmpeg, libass and the database."""
    cfg = get_config()
    ok = True
    try:
        require_ffmpeg()
        typer.echo("ffmpeg, ffprobe: ok")
        for name in ("ass", "ebur128"):
            has = ffmpeg_has_filter(name)
            ok &= has
            typer.echo(f"ffmpeg filter {name}: {'ok' if has else 'MISSING'}")
    except MissingDependency as exc:
        ok = False
        typer.secho(str(exc), fg=typer.colors.RED)
    init_db(get_engine(cfg.paths.db))
    typer.echo(f"database: {cfg.paths.db}")
    typer.echo(f"llm provider: {cfg.settings.llm.provider}")
    raise typer.Exit(0 if ok else 1)


def _engine():
    cfg = get_config()
    engine = get_engine(cfg.paths.db)
    try:
        init_db(engine)
    except SchemaOutOfDate as exc:
        raise fail(str(exc)) from exc
    return cfg, engine


def _show_result(result) -> None:
    for warning in result.warnings:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    typer.echo(f"{result.path}  ({result.duration:.1f}s, style {result.style_id}, voice {result.voice})")


@app.command()
def render(
    video: Path = typer.Option(None, exists=True, dir_okay=False, help="Source video file."),
    start: float = typer.Option(None, help="Window start in the source, seconds."),
    end: float = typer.Option(None, help="Window end in the source, seconds."),
    script: str = typer.Option(None, help="Original voiceover text (not a transcript of the source)."),
    hook: str = typer.Option("", help="Optional hook, spoken before the script."),
    title: str = typer.Option("", help="Title overlay at the top of the frame."),
    credit: str = typer.Option("", help="On-screen source credit, e.g. 'Source: NASA (public domain)'."),
    style: str = typer.Option(None, help="Style id from config/styles.yaml (default: first)."),
    voice: str = typer.Option(None, help="Override the TTS voice."),
    crop: str = typer.Option(None, help="center | face (default from settings)."),
    out: Path = typer.Option(None, help="Output MP4 (default: data/out/<date>/<slug>.mp4)."),
    plan_id: int = typer.Option(None, help="Rerender a saved ClipPlan instead of passing the flags above."),
    ignore_cap: bool = typer.Option(False, help="Render even if the daily clip cap is reached."),
) -> None:
    """Render one 1080x1920 clip: from a video + window + script, or from a saved --plan-id."""
    from clipper.edit.compose import RenderSpec, render_clip
    from clipper.pipeline import render_plan

    need_ffmpeg()
    cfg, engine = _engine()
    try:
        if plan_id is not None:
            clip, result = render_plan(cfg, engine, plan_id, voice=voice, crop_mode=crop, ignore_cap=ignore_cap)
            typer.echo(f"clip {clip.id} saved (pending review)")
            return _show_result(result)
        if video is None or start is None or end is None or not script:
            raise fail("pass --video, --start, --end and --script (or --plan-id to rerender a saved plan)")
        slug = slugify(title or script)
        out = out or cfg.paths.out / date.today().isoformat() / f"{slug}.mp4"
        spec = RenderSpec(
            video=video, start=start, end=end, script=script, hook=hook, title=title,
            credit=credit, style_id=style, voice=voice, crop_mode=crop,
        )
        _show_result(render_clip(spec, cfg, out, cfg.paths.work / f"render-{slug}"))
    except (ValueError, KeyError, NotImplementedError, DailyCapReached) as exc:
        raise fail(str(exc)) from exc


@app.command()
def make(
    url: str = typer.Option(None, help="Source video URL (YouTube). Prefer Creative Commons videos."),
    video: Path = typer.Option(None, exists=True, dir_okay=False, help="Or a local video file."),
    credit: str = typer.Option(None, help="Creator credit for --video (required there), e.g. 'NASA'."),
    license: str = typer.Option("local", help="License of --video: cc-by | pd | local | standard."),
    title: str = typer.Option(None, help="Source title for --video (context for the writer)."),
    style: str = typer.Option(None, help="Style id from config/styles.yaml."),
    crop: str = typer.Option(None, help="center | face."),
    provider: str = typer.Option(None, help="LLM provider override: gemini | groq | ollama."),
    plan_only: bool = typer.Option(False, help="Stop after writing the plan (render later with --plan-id)."),
    allow_sensitive: bool = typer.Option(False, help="Override the sensitive-topic guard."),
    allow_similar: bool = typer.Option(False, help="Skip the similarity check against recent clips."),
    ignore_cap: bool = typer.Option(False, help="Render even if the daily clip cap is reached."),
) -> None:
    """URL (or file) to finished clip: gather, analyze, write, render. Review before posting."""
    from clipper import pipeline
    from clipper.gather.license import license_warning
    from clipper.gather.video import SourceTooLong
    from edge_tts.exceptions import EdgeTTSException
    from yt_dlp.utils import DownloadError

    from clipper.media import FFmpegError
    from clipper.write.llm import LLMError, make_llm
    from clipper.write.planner import PlanError, SensitiveTopicError

    if bool(url) == bool(video):
        raise fail("pass exactly one of --url or --video")
    if video and not credit:
        raise fail("--credit is required with --video: every clip carries an on-screen source credit")
    need_ffmpeg()
    cfg, engine = _engine()
    if provider:
        cfg.settings.llm.provider = provider

    def step(msg: str) -> None:
        typer.secho(f"==> {msg}", fg=typer.colors.CYAN, err=True)

    try:
        step("gather")
        asset = (
            pipeline.gather_url(cfg, engine, url)
            if url
            else pipeline.gather_local(cfg, engine, video, creator=credit, license_code=license, title=title)
        )
        typer.echo(f"asset {asset.id}: {asset.title} [{asset.license}] {asset.duration:.0f}s")
        if (warn := license_warning(asset.license)):
            typer.secho(f"warning: {warn}", fg=typer.colors.YELLOW, err=True)

        step(f"analyze (whisper {cfg.settings.analysis.whisper_model}, scene cuts, loudness)")
        analysis = pipeline.analyze_asset(cfg, asset)
        typer.echo(f"{len(analysis.transcript.segments)} speech segments, {len(analysis.candidates)} candidate windows")

        step(f"write ({cfg.settings.llm.provider}: {cfg.settings.llm.models.get(cfg.settings.llm.provider)})")
        plan = pipeline.plan_asset(
            cfg, engine, asset, analysis, make_llm(cfg.settings.llm), style_id=style, allow_sensitive=allow_sensitive,
            allow_similar=allow_similar,
        )
        seg = plan.parsed_segments()[0]
        typer.echo(f"plan {plan.id}: window {seg.start:.1f}-{seg.end:.1f}s\n  title: {plan.title}\n  hook:  {plan.hook}\n  take:  {plan.script}")
        if plan_only:
            typer.echo(f"render it with: clipper render --plan-id {plan.id}")
            return

        step("render")
        clip, result = pipeline.render_plan(cfg, engine, plan.id, crop_mode=crop, ignore_cap=ignore_cap)
        typer.echo(f"clip {clip.id} saved with review_status=pending. Watch it before posting anywhere.")
        _show_result(result)
    except SensitiveTopicError as exc:
        raise fail(f"skipped, sensitive topic: {exc}", 2) from exc
    except (PlanError, LLMError, SourceTooLong, DailyCapReached, ValueError, KeyError, FileNotFoundError, NotImplementedError) as exc:
        raise fail(str(exc)) from exc
    except (DownloadError, EdgeTTSException, FFmpegError, RuntimeError) as exc:
        raise fail(f"{exc.__class__.__name__}: {exc}") from exc


@app.command()
def topics(
    limit: int = typer.Option(15, min=1, help="Rows to show."),
    status: str = typer.Option("new", help="new | approved | skipped | used."),
) -> None:
    """List saved topics with their ids (use an id with `clipper gather --topic`)."""
    from rich.console import Console
    from rich.table import Table
    from sqlmodel import Session, select

    from clipper.models import Asset, Topic

    cfg, engine = _engine()
    with Session(engine) as s:
        rows = s.exec(select(Topic).where(Topic.status == status).order_by(Topic.score.desc()).limit(limit)).all()
        counts = {t.id: len(s.exec(select(Asset).where(Asset.topic_id == t.id)).all()) for t in rows}
    if not rows:
        raise fail(f"no topics with status '{status}'. Run `clipper trends` first.")
    table = Table(title=f"Topics ({status})")
    for col in ("id", "score", "niche", "title", "assets"):
        table.add_column(col, overflow="fold" if col == "title" else "ellipsis")
    for t in rows:
        table.add_row(str(t.id), f"{t.score:.2f}", t.niche or "-", t.title, str(counts[t.id]))
    Console().print(table)


@app.command()
def gather(
    topic: int = typer.Option(..., help="Topic id (see `clipper topics`)."),
    query: str = typer.Option(None, help="Search words for video and stock (default: from the topic title)."),
    url: list[str] = typer.Option(None, help="Extra article URL(s) to read for this topic."),
    articles: bool = typer.Option(True, help="Fetch article text (writer context)."),
    video: bool = typer.Option(True, help="Search and download Creative Commons YouTube video."),
    stock: bool = typer.Option(True, help="Download Pexels/Pixabay stock footage."),
) -> None:
    """Collect articles, Creative Commons video and stock B-roll for a topic, with licenses recorded."""
    from rich.console import Console
    from rich.table import Table

    from clipper import pipeline
    from clipper.gather.license import license_warning
    from clipper.gather.rules import source_cap

    cfg, engine = _engine()
    try:
        report = pipeline.gather_topic(
            cfg, engine, topic, query=query, extra_urls=list(url or []), articles=articles, video=video, stock=stock,
        )
    except KeyError as exc:
        raise fail(str(exc.args[0])) from exc
    for warning in report.warnings:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    if not report.assets:
        raise fail("nothing was gathered for this topic. See the warnings above.")
    table = Table(title=f"Assets for topic {topic} (search: '{report.query}')")
    for col in ("id", "kind", "license", "max secs", "creator", "length", "title"):
        table.add_column(col, overflow="fold" if col == "title" else "ellipsis")
    for a in report.assets:
        footage = a.kind != "article"
        table.add_row(
            str(a.id), a.kind, a.license, f"{source_cap(cfg, a.license):g}" if footage else "-",
            a.creator or "-", f"{a.duration:.0f}s" if a.duration else "-", a.title or a.url or "",
        )
    Console().print(table)
    for a in report.assets:
        if a.kind != "article" and (w := license_warning(a.license)):
            typer.secho(f"warning: asset {a.id}: {w}", fg=typer.colors.YELLOW, err=True)
    typer.echo("files are under data/raw/. Articles are writer context only; footage is capped per license.")


@app.command()
def plan(
    topic: int = typer.Option(..., help="Topic id with gathered assets (see `clipper topics`, `clipper gather`)."),
    mode: str = typer.Option("auto", help="auto | montage | text-stock. auto: montage if licensed video exists, else text-stock."),
    style: str = typer.Option(None, help="Style id from config/styles.yaml."),
    provider: str = typer.Option(None, help="LLM provider override: gemini | groq | ollama."),
    include_standard: bool = typer.Option(False, help="Also use footage under the default YouTube license (5s cap, needs your own clearance)."),
    allow_sensitive: bool = typer.Option(False, help="Override the sensitive-topic guard."),
    allow_similar: bool = typer.Option(False, help="Skip the similarity check against recent clips."),
    ignore_cap: bool = typer.Option(False, help="Render even if the daily clip cap is reached."),
    render_now: bool = typer.Option(False, "--render", help="Render the clip right after writing the plan."),
) -> None:
    """Write a multi-shot clip plan (montage or text-plus-stock) for a gathered topic, optionally render it."""
    from clipper import pipeline
    from edge_tts.exceptions import EdgeTTSException

    from clipper.gather.rules import ThirdPartyLimit
    from clipper.media import FFmpegError
    from clipper.write.llm import LLMError, make_llm
    from clipper.write.planner import PlanError, SensitiveTopicError

    mode = mode.replace("-", "_")
    if render_now:
        need_ffmpeg()
    cfg, engine = _engine()
    if provider:
        cfg.settings.llm.provider = provider
    try:
        typer.secho(f"==> write ({cfg.settings.llm.provider}: {cfg.settings.llm.models.get(cfg.settings.llm.provider)})",
                    fg=typer.colors.CYAN, err=True)
        p = pipeline.plan_topic(cfg, engine, topic, make_llm(cfg.settings.llm), mode=mode, style_id=style,
                                allow_sensitive=allow_sensitive, include_standard=include_standard, allow_similar=allow_similar)
        typer.echo(f"plan {p.id} ({p.mode}, {len(p.segments)} shots)\n  title: {p.title}")
        beats = [p.hook, *pipeline_sentences(p.script)]
        for i, (beat, seg) in enumerate(zip(beats, p.segments), start=1):
            card = p.on_screen_text[i - 1] if i - 1 < len(p.on_screen_text) else ""
            typer.echo(f"  {i}. [{seg['asset_id']} {seg['start']:.1f}-{seg['end']:.1f}s] {beat}   <{card}>")
        if not render_now:
            typer.echo(f"render it with: clipper render --plan-id {p.id}")
            return
        typer.secho("==> render", fg=typer.colors.CYAN, err=True)
        clip, result = pipeline.render_plan(cfg, engine, p.id, ignore_cap=ignore_cap)
        typer.echo(f"clip {clip.id} saved with review_status=pending. Watch it before posting anywhere.")
        _show_result(result)
    except SensitiveTopicError as exc:
        raise fail(f"skipped, sensitive topic: {exc}", 2) from exc
    except (PlanError, LLMError, ThirdPartyLimit, DailyCapReached, ValueError, KeyError, FileNotFoundError) as exc:
        raise fail(str(exc.args[0]) if isinstance(exc, KeyError) else str(exc)) from exc
    except (EdgeTTSException, FFmpegError, RuntimeError) as exc:
        raise fail(f"{exc.__class__.__name__}: {exc}") from exc


@app.command()
def guards() -> None:
    """Show the originality guards' current state: style rotation, daily cap, similarity history."""
    from clipper import guards as g

    cfg, engine = _engine()
    s = cfg.settings.guards
    made = g.clips_last_24h(engine)
    typer.echo(f"daily cap:   {made} of {s.daily_cap} clips in the last 24 hours" + ("  (REACHED)" if s.daily_cap and made >= s.daily_cap else ""))
    typer.echo(f"next style:  {g.pick_style(cfg, engine)}  (rotation {'on' if s.rotate_styles else 'off'}; styles: {', '.join(x.id for x in cfg.styles)})")
    typer.echo(f"similarity:  new scripts are compared with {len(g.recent_scripts(cfg, engine))} recent clips (window {s.similarity_window}, threshold {s.similarity_threshold})")
    typer.echo("sensitive:   " + ", ".join(f"{cat} ({len(p)})" for cat, p in cfg.blocklist_categories.items()))


@app.command()
def review(
    port: int = typer.Option(8765, help="Port on 127.0.0.1."),
    open_browser: bool = typer.Option(True, "--open/--no-open", help="Open the page in your browser."),
) -> None:
    """Open the local review page: watch each clip, edit its text, approve or reject, and upload an approved clip when you click Upload."""
    import threading
    import webbrowser

    import uvicorn

    from clipper.review.app import create_app

    cfg, engine = _engine()
    url = f"http://127.0.0.1:{port}"
    typer.echo(f"review page at {url}  (Ctrl+C to stop)")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(create_app(cfg, engine), host="127.0.0.1", port=port, log_level="warning")


@app.command()
def run(
    top: int = typer.Option(3, min=1, help="How many clips to make."),
    days: float = typer.Option(2, min=0.5, max=3, help="Trend look-back in days."),
    niche: str = typer.Option(None, help="Only this niche from config/niches.yaml."),
    provider: str = typer.Option(None, help="LLM provider override: gemini | groq | ollama."),
    skip_trends: bool = typer.Option(False, help="Use the topics already saved as status=new instead of fetching trends."),
    allow_similar: bool = typer.Option(False, help="Skip the similarity check against recent clips."),
) -> None:
    """Trends to rendered clips for the top topics, then review them with `clipper review`."""
    from rich.console import Console
    from rich.table import Table

    from clipper.batch import run_batch
    from clipper.write.llm import make_llm

    need_ffmpeg()
    cfg, engine = _engine()
    if provider:
        cfg.settings.llm.provider = provider

    def say(msg: str) -> None:
        typer.secho(msg, fg=typer.colors.CYAN, err=True)

    outcomes, warnings = run_batch(
        cfg, engine, make_llm(cfg.settings.llm), top=top, days=days, niche=niche, say=say,
        allow_similar=allow_similar, fresh_trends=not skip_trends,
    )
    for w in warnings:
        typer.secho(f"warning: {w}", fg=typer.colors.YELLOW, err=True)
    if not outcomes:
        raise fail("no topics were tried. Run `clipper trends` to see why, or lift the cap with guards.daily_cap.")
    table = Table(title="Batch result")
    for col in ("topic", "result", "clip", "title / detail"):
        table.add_column(col, overflow="fold" if col.startswith("title") else "ellipsis")
    for o in outcomes:
        table.add_row(str(o.topic_id), o.result, str(o.clip_id or "-"), f"{o.title}\n{o.detail}" if o.detail else o.title)
    Console().print(table)
    made = sum(1 for o in outcomes if o.result == "rendered")
    typer.echo(f"{made} clip(s) waiting for review: run `clipper review`")
    raise typer.Exit(0 if made else 1)


auth_app = typer.Typer(help="Sign in to a publishing platform.")
app.add_typer(auth_app, name="auth")


@auth_app.command("youtube")
def auth_youtube(
    manage: bool = typer.Option(False, "--manage", help="Also allow editing videos (needed to change visibility after upload). Broader than the default."),
) -> None:
    """Sign in to YouTube once (opens your browser). The token stays in data/youtube_token.json."""
    import httpx

    from clipper.publish import youtube

    cfg = get_config()
    try:
        with httpx.Client(timeout=20.0) as client:
            youtube.authorize(cfg, client, say=typer.echo, manage=manage)
    except youtube.PublishError as exc:
        raise fail(str(exc)) from exc
    typer.echo(f"signed in{' with permission to edit videos' if manage else ''}. token saved to {youtube.token_path(cfg)} (readable only by you)")


@app.command()
def publish(
    clip: int = typer.Option(None, help="Clip id to upload (see `clipper review`). It must be approved."),
    next_approved: bool = typer.Option(False, "--next", help="Upload the oldest approved clip that is not on YouTube yet."),
    privacy: str = typer.Option(None, help="private | unlisted | public (default from settings: private)."),
    synthetic: bool = typer.Option(None, "--synthetic/--no-synthetic", help="Set YouTube's altered or synthetic content flag (guard 8)."),
    dry_run: bool = typer.Option(False, help="Show exactly what would be uploaded and send nothing."),
) -> None:
    """Upload one approved clip to YouTube. Only clips you approved in `clipper review` can go."""
    import json

    from clipper import publish as pub
    from clipper.publish.youtube import PublishError

    if bool(clip) == next_approved:
        raise fail("pass exactly one of --clip ID or --next")
    cfg, engine = _engine()
    try:
        if next_approved:
            clip = pub.next_approved(engine)
            if clip is None:
                raise fail("no approved clip is waiting. Approve one in `clipper review`.")
        result = pub.publish_clip(cfg, engine, clip, privacy=privacy, synthetic=synthetic, dry_run=dry_run)
    except PublishError as exc:
        raise fail(str(exc)) from exc
    if result.dry_run:
        typer.echo(f"dry run for clip {clip}; nothing was sent. The upload would carry:")
        typer.echo(json.dumps(result.metadata, indent=2, ensure_ascii=False))
        return
    typer.echo(f"uploaded clip {clip} as {result.metadata['status']['privacyStatus']}: {result.url}")
    if result.metadata["status"]["privacyStatus"] != "public":
        typer.echo("Check it in YouTube Studio, then change its visibility there.")


@app.command()
def uploads() -> None:
    """List what has been uploaded."""
    from rich.console import Console
    from rich.table import Table
    from sqlmodel import Session, select

    from clipper.models import Upload
    from clipper.publish import watch_url

    cfg, engine = _engine()
    with Session(engine) as s:
        rows = s.exec(select(Upload).order_by(Upload.id.desc())).all()
    if not rows:
        raise fail("nothing uploaded yet.")
    table = Table(title="Uploads")
    for col in ("clip", "platform", "when (UTC)", "link"):
        table.add_column(col, overflow="fold")
    for u in rows:
        table.add_row(str(u.clip_id), u.platform, u.posted_at.strftime("%Y-%m-%d %H:%M") if u.posted_at else "-", watch_url(u.platform_id or "?"))
    Console().print(table)


def pipeline_sentences(text: str) -> list[str]:
    from clipper.edit.montage import sentences

    return sentences(text)


@app.command()
def trends(
    days: float = typer.Option(2, min=0.5, max=3, help="Look back this many days (1 to 3 is the sweet spot)."),
    niche: str = typer.Option(None, help="Only this niche from config/niches.yaml."),
    limit: int = typer.Option(20, min=1, help="Rows to show."),
    save: bool = typer.Option(True, help="Store the topics in the database (status=new)."),
) -> None:
    """Rank what is trending right now across Hacker News, Wikipedia, RSS, Reddit and YouTube."""
    from rich.console import Console
    from rich.table import Table

    from clipper.trends.radar import run_radar

    cfg, engine = _engine()
    try:
        result = run_radar(cfg, engine, days=days, niche=niche, limit=limit, save=save)
    except KeyError as exc:
        raise fail(str(exc.args[0])) from exc
    for warning in result.warnings:
        typer.secho(f"warning: {warning}", fg=typer.colors.YELLOW, err=True)
    if not result.topics:
        raise fail("no topics found (every source failed or came back empty). See the warnings above.")
    table = Table(title=f"Trending in the last {days:g} day(s): {result.items_seen} items from the sources")
    for col in ("#", "score", "niche", "title", "sources"):
        table.add_column(col, overflow="fold" if col == "title" else "ellipsis")
    for i, t in enumerate(result.topics, start=1):
        table.add_row(str(i), f"{t.score:.2f}", t.niche or "-", t.title, ", ".join(t.source_names))
    Console().print(table)
    if result.dropped_sensitive:
        typer.echo(f"{result.dropped_sensitive} sensitive topic(s) skipped (blocklist in config/niches.yaml)")
    if save:
        typer.echo("saved to the database as status=new")


if __name__ == "__main__":
    app()
