"""Render one clip: crop to 9:16, voiceover, ducked source audio, captions, title, credit."""

from __future__ import annotations

import json
from pathlib import Path

from pydantic import BaseModel

from clipper.analyze.loudness import gain_to_target_db
from clipper.config import Config
from clipper.edit.captions import build_ass
from clipper.edit.reframe import crop_box, pick_center_x
from clipper.media import probe, run_ffmpeg
from clipper.voice import Synthesizer, VoiceResult, get_synthesizer


FIT_TOLERANCE_S = 0.05  # a voiceover this close to the window length counts as fitting


class RenderSpec(BaseModel):
    video: Path
    start: float
    end: float
    script: str
    hook: str = ""
    title: str = ""
    credit: str = ""  # shown on screen for the whole clip, e.g. "Source: NASA (public domain)"
    style_id: str | None = None
    voice: str | None = None
    crop_mode: str | None = None  # center | face; None uses settings
    source_cap: float | None = None  # per-license cap on borrowed footage (gather.rules); never raises the global cap

    @property
    def voiceover(self) -> str:
        return f"{self.hook.strip()} {self.script.strip()}".strip()


class RenderResult(BaseModel):
    path: Path
    duration: float
    voice_duration: float
    source_seconds: float
    style_id: str
    voice: str
    warnings: list[str] = []


def render_clip(
    spec: RenderSpec,
    cfg: Config,
    out_path: Path,
    workdir: Path,
    synth: Synthesizer | None = None,
) -> RenderResult:
    rs = cfg.settings.render
    out_path, workdir = Path(out_path).resolve(), Path(workdir).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)

    if not spec.voiceover:
        raise ValueError("script is empty: every clip needs an original voiceover")
    info = probe(spec.video)
    if not info.has_video:
        raise ValueError(f"{spec.video} has no video stream")
    if not (0 <= spec.start < spec.end <= info.duration + 0.05):
        raise ValueError(
            f"window {spec.start}-{spec.end}s is outside the source (length {info.duration:.1f}s)"
        )
    window = spec.end - spec.start
    cap = min(rs.max_source_seconds, spec.source_cap) if spec.source_cap else rs.max_source_seconds
    if window > cap + 1e-6:
        raise ValueError(
            f"window is {window:.1f}s but the third-party footage cap is {cap:g}s "
            "(originality guard 3; change render.max_source_seconds only on purpose)"
        )

    style = cfg.style(spec.style_id)
    voice_name = spec.voice or style.voice or cfg.settings.voice.default_voice
    synth = synth or get_synthesizer(cfg.settings.voice.provider)
    voice: VoiceResult = synth(spec.voiceover, workdir / "voice.mp3", voice_name, cfg.settings.voice.rate)

    warnings: list[str] = []
    needed = rs.voice_delay_s + voice.duration + rs.tail_s
    src_len, total = window, window
    if needed > window + FIT_TOLERANCE_S:
        # Voiceover outruns the window: borrow more footage up to the cap, then hold the last frame.
        src_len = min(needed, info.duration - spec.start, cap)
        total = max(src_len, needed)
        warnings.append(
            f"script needs {needed:.1f}s but the window is {window:.1f}s; shorten the script for a tighter clip"
        )
    pad = max(total - src_len, 0.0)
    if pad > FIT_TOLERANCE_S:
        warnings.append(f"held the last frame for {pad:.1f}s (not enough footage left under the cap)")

    center_x = pick_center_x(spec.video, spec.start, spec.start + src_len, spec.crop_mode or rs.crop_mode)
    box = crop_box(info.width, info.height, rs.width, rs.height, center_x)

    ass = build_ass(
        voice.words,
        style,
        total_duration=total,
        width=rs.width,
        height=rs.height,
        offset=rs.voice_delay_s,
        title=spec.title,
        credit=spec.credit,
    )
    (workdir / "captions.ass").write_text(ass, encoding="utf-8")

    vf = [
        f"crop={box.w}:{box.h}:{box.x}:{box.y}",
        f"scale={rs.width}:{rs.height}:flags=lanczos",
        "setsar=1",
        f"fps={rs.fps}",
    ]
    if pad > FIT_TOLERANCE_S:
        vf.append(f"tpad=stop_mode=clone:stop_duration={pad:.3f}")
    ass_filter = "ass=captions.ass"
    if cfg.paths.fonts.is_dir() and any(cfg.paths.fonts.iterdir()):
        ass_filter += f":fontsdir={cfg.paths.fonts}"
    vf.append(ass_filter)

    delay_ms = round(rs.voice_delay_s * 1000)
    # Bring the voice to about -16 LUFS with a measured, clamped gain (loudnorm yields NaN on silence).
    voice_gain = gain_to_target_db(voice.audio_path)
    voice_chain = (
        f"[1:a]volume={voice_gain:.2f}dB,alimiter=limit=0.89,aresample=48000,adelay={delay_ms}|{delay_ms}[vo]"
    )
    if info.has_audio:
        graph = (
            f"[0:v]{','.join(vf)}[v];"
            f"[0:a]aresample=48000,volume={rs.source_audio_level}[bg];"
            f"{voice_chain};"
            f"[bg][vo]amix=inputs=2:duration=longest:normalize=0,"
            f"afade=t=out:st={max(total - 0.3, 0):.3f}:d=0.3[a]"
        )
    else:
        graph = (
            f"[0:v]{','.join(vf)}[v];{voice_chain};"
            f"[vo]afade=t=out:st={max(total - 0.3, 0):.3f}:d=0.3[a]"
        )

    run_ffmpeg(
        [
            "-ss", f"{spec.start:.3f}", "-t", f"{src_len:.3f}", "-i", str(Path(spec.video).resolve()),
            "-i", str(voice.audio_path),
            "-filter_complex", graph,
            "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", str(rs.crf),
            "-profile:v", "high", "-pix_fmt", "yuv420p", "-r", str(rs.fps),
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000",
            "-movflags", "+faststart",
            "-t", f"{total:.3f}",
            str(out_path),
        ],
        cwd=workdir,  # so `ass=captions.ass` needs no filter-path escaping
    )

    result = RenderResult(
        path=out_path,
        duration=probe(out_path).duration,
        voice_duration=voice.duration,
        source_seconds=src_len,
        style_id=style.id,
        voice=voice_name,
        warnings=warnings,
    )
    out_path.with_suffix(".json").write_text(
        json.dumps({"spec": json.loads(spec.model_dump_json()), "result": json.loads(result.model_dump_json())}, indent=2)
    )
    return result
