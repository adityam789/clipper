"""Render a montage or text-plus-stock clip: several shots cut to the beats of one voiceover.

Shot i covers sentence i of the narration. Cuts land just before each sentence is spoken, so the
picture changes with the voice. Third-party seconds are budgeted here (originality guard 3): a shot
borrows only what its asset's license cap and the clip total allow, and holds its last frame for the rest.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

from pydantic import BaseModel

from clipper.analyze.loudness import gain_to_target_db
from clipper.config import Config
from clipper.edit.captions import Card, build_ass
from clipper.edit.compose import FIT_TOLERANCE_S, RenderResult
from clipper.edit.reframe import crop_box, pick_center_x
from clipper.gather.license import montage_credit
from clipper.gather.rules import ThirdPartyLimit, check_pieces, source_cap
from clipper.media import probe, run_ffmpeg
from clipper.voice import Synthesizer, VoiceResult, WordTiming, get_synthesizer


class ShotSpec(BaseModel):
    video: Path
    start: float  # where in the asset this shot begins
    asset_id: int
    license: str
    creator: str | None = None
    title: str | None = None


class MontageSpec(BaseModel):
    shots: list[ShotSpec]
    hook: str
    script: str
    on_screen_text: list[str] = []
    title: str = ""
    style_id: str | None = None
    voice: str | None = None
    crop_mode: str | None = None
    mode: str = "montage"  # montage | text_stock

    @property
    def voiceover(self) -> str:
        return f"{self.hook.strip()} {self.script.strip()}".strip()


def sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", text.strip()) if s]


def beat_starts(words: list[WordTiming], beats: list[str]) -> list[float]:
    """Voice-relative start time of each sentence's first word.

    Sentence ends in the timed words (restored punctuation) mark the beats; if their count disagrees
    with the script's sentences (abbreviations like 'U.S.'), fall back to splitting by word share.
    """
    if not words or not beats:
        raise ValueError("no timed words: the voiceover has nothing to cut to")
    firsts = [0]
    for i, w in enumerate(words[:-1]):
        if re.search(r"[.!?][\"')”’]*$", w.text):
            firsts.append(i + 1)
    if len(firsts) == len(beats):
        return [words[i].start for i in firsts]
    counts = [max(len(b.split()), 1) for b in beats]
    total, n, done, out = sum(counts), len(words), 0, []
    for c in counts:
        out.append(words[min(round(done / total * n), n - 1)].start)
        done += c
    return out


def cut_times(starts: list[float], total: float, cfg: Config, voice_delay: float) -> list[float]:
    """Shot boundaries t_0..t_n on the clip timeline: first cut at 0, last at `total`, none closer than min_shot_s."""
    m = cfg.settings.montage
    cuts = [0.0]
    for s in starts[1:]:
        cuts.append(max(voice_delay + s - m.cut_lead_s, cuts[-1] + m.min_shot_s))
    cuts.append(total)
    if total - cuts[-2] < m.min_shot_s - 1e-6:
        raise ValueError(
            f"the narration is too short for {len(starts)} shots (last shot would be {total - cuts[-2]:.1f}s). "
            "Use fewer shots or a longer script"
        )
    return cuts


def render_montage(
    spec: MontageSpec, cfg: Config, out_path: Path, workdir: Path, synth: Synthesizer | None = None,
) -> RenderResult:
    rs = cfg.settings.render
    out_path, workdir = Path(out_path).resolve(), Path(workdir).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    workdir.mkdir(parents=True, exist_ok=True)
    if spec.mode not in ("montage", "text_stock"):
        raise ValueError(f"unknown montage mode '{spec.mode}'")
    if not spec.voiceover:
        raise ValueError("script is empty: every clip needs an original voiceover")
    beats = sentences(spec.voiceover)
    if len(beats) != len(spec.shots):
        raise ValueError(
            f"the voiceover has {len(beats)} sentence(s) but the plan has {len(spec.shots)} shot(s): "
            "each shot covers one sentence. Edit the script or the shots so they match"
        )

    infos = {}
    for shot in spec.shots:
        info = infos.get(shot.video) or probe(shot.video)
        if not info.has_video:
            raise ValueError(f"{shot.video} has no video stream")
        if not 0 <= shot.start < info.duration:
            raise ValueError(f"shot starts at {shot.start}s but {shot.video.name} is {info.duration:.1f}s long")
        infos[shot.video] = info

    style = cfg.style(spec.style_id)
    voice_name = spec.voice or style.voice or cfg.settings.voice.default_voice
    synth = synth or get_synthesizer(cfg.settings.voice.provider)
    voice: VoiceResult = synth(spec.voiceover, workdir / "voice.mp3", voice_name, cfg.settings.voice.rate)

    total = rs.voice_delay_s + voice.duration + rs.tail_s
    cuts = cut_times(beat_starts(voice.words, beats), total, cfg, rs.voice_delay_s)

    # Budget third-party seconds (guard 3): shots sharing an asset split its license allowance, then the clip
    # total is shared out. Scaling keeps every shot on screen; each holds its last frame for what it cannot borrow.
    warnings: list[str] = []
    durs = [cuts[i + 1] - cuts[i] for i in range(len(spec.shots))]
    srcs = [min(d, infos[sh.video].duration - sh.start) for d, sh in zip(durs, spec.shots)]
    for asset_id in {sh.asset_id for sh in spec.shots}:
        mine = [i for i, sh in enumerate(spec.shots) if sh.asset_id == asset_id]
        have, cap = sum(srcs[i] for i in mine), source_cap(cfg, spec.shots[mine[0]].license)
        if have > cap:
            for i in mine:
                srcs[i] *= cap / have
    if sum(srcs) > cfg.settings.gather.max_total_source_s:
        scale = cfg.settings.gather.max_total_source_s / sum(srcs)
        srcs = [x * scale for x in srcs]
    plan_shots = []  # (shot, src_seconds, pad_seconds, duration)
    for i, (shot, dur, src) in enumerate(zip(spec.shots, durs, srcs)):
        if src < 0.2:
            raise ThirdPartyLimit(
                f"shot {i + 1} would get only {src:.2f}s of footage under the caps for license '{shot.license}' "
                "(originality guard 3). Use more assets or fewer shots"
            )
        pad = dur - src
        if pad > FIT_TOLERANCE_S:
            warnings.append(f"shot {i + 1} holds its last frame for {pad:.1f}s (footage or license cap ran out)")
        plan_shots.append((shot, src, pad, dur))
    spent_total = sum(srcs)
    check_pieces(cfg, [(src, shot.license, shot.asset_id) for shot, src, _, _ in plan_shots])

    credit = montage_credit([(s.license, s.creator, s.title) for s in spec.shots])
    texts = list(spec.on_screen_text) + [""] * len(spec.shots)
    cards = [Card(text=texts[i], start=cuts[i] + 0.05, end=cuts[i + 1] - 0.05) for i in range(len(spec.shots))]
    ass = build_ass(
        voice.words, style, total_duration=total, width=rs.width, height=rs.height, offset=rs.voice_delay_s,
        title=spec.title, credit=credit, cards=cards, card_scale=1.5 if spec.mode == "text_stock" else 1.15,
    )
    (workdir / "captions.ass").write_text(ass, encoding="utf-8")

    inputs: list[str] = []
    vparts: list[str] = []
    aparts: list[str] = []
    keep_source_audio = spec.mode == "montage" and any(infos[s.video].has_audio for s in spec.shots)
    for i, (shot, src, pad, dur) in enumerate(plan_shots):
        info = infos[shot.video]
        center_x = pick_center_x(shot.video, shot.start, shot.start + src, spec.crop_mode or rs.crop_mode)
        box = crop_box(info.width, info.height, rs.width, rs.height, center_x)
        inputs += ["-ss", f"{shot.start:.3f}", "-t", f"{src:.3f}", "-i", str(Path(shot.video).resolve())]
        chain = [f"crop={box.w}:{box.h}:{box.x}:{box.y}", f"scale={rs.width}:{rs.height}:flags=lanczos", "setsar=1", f"fps={rs.fps}"]
        if pad > FIT_TOLERANCE_S:
            chain.append(f"tpad=stop_mode=clone:stop_duration={pad:.3f}")
        chain.append("setpts=PTS-STARTPTS")
        vparts.append(f"[{i}:v]{','.join(chain)}[v{i}]")
        if keep_source_audio:
            if info.has_audio:
                aparts.append(
                    f"[{i}:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                    f"apad=whole_dur={dur:.3f},atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[a{i}]"
                )
            else:
                aparts.append(f"anullsrc=r=48000:cl=stereo,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS[a{i}]")
    n = len(plan_shots)
    inputs += ["-i", str(voice.audio_path)]
    ass_filter = "ass=captions.ass"
    if cfg.paths.fonts.is_dir() and any(cfg.paths.fonts.iterdir()):
        ass_filter += f":fontsdir={cfg.paths.fonts}"
    delay_ms = round(rs.voice_delay_s * 1000)
    voice_gain = gain_to_target_db(voice.audio_path)
    graph = vparts + [
        "".join(f"[v{i}]" for i in range(n)) + f"concat=n={n}:v=1:a=0[vc]",
        f"[vc]{ass_filter}[v]",
        f"[{n}:a]volume={voice_gain:.2f}dB,alimiter=limit=0.89,aresample=48000,adelay={delay_ms}|{delay_ms}[vo]",
    ]
    fade = f"afade=t=out:st={max(total - 0.3, 0):.3f}:d=0.3"
    if keep_source_audio:
        graph += aparts + [
            "".join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1,volume={rs.source_audio_level}[bg]",
            f"[bg][vo]amix=inputs=2:duration=longest:normalize=0,{fade}[a]",
        ]
    else:  # text-plus-stock: the narration is the whole soundtrack
        graph.append(f"[vo]{fade}[a]")

    run_ffmpeg(
        [
            *inputs, "-filter_complex", ";".join(graph), "-map", "[v]", "-map", "[a]",
            "-c:v", "libx264", "-preset", "medium", "-crf", str(rs.crf), "-profile:v", "high", "-pix_fmt", "yuv420p",
            "-r", str(rs.fps), "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-movflags", "+faststart",
            "-t", f"{total:.3f}", str(out_path),
        ],
        cwd=workdir,
    )

    result = RenderResult(
        path=out_path, duration=probe(out_path).duration, voice_duration=voice.duration, source_seconds=spent_total,
        style_id=style.id, voice=voice_name, warnings=warnings,
    )
    out_path.with_suffix(".json").write_text(json.dumps({
        "spec": json.loads(spec.model_dump_json()), "cuts": [round(c, 3) for c in cuts], "credit": credit,
        "result": json.loads(result.model_dump_json()),
    }, indent=2))
    return result
