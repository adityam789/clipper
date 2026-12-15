"""Word-level ASS captions, plus the title and credit lines, in one subtitle file."""

from __future__ import annotations

from pydantic import BaseModel

from clipper.config import Style
from clipper.voice import WordTiming


class Card(BaseModel):
    """Short on-screen text that pops in for one beat (montage and text-plus-stock clips)."""

    text: str
    start: float
    end: float


def ass_color(hex_rgb: str, alpha: int = 0) -> str:
    """'#RRGGBB' -> ASS '&HAABBGGRR' (alpha 0 = opaque)."""
    h = hex_rgb.lstrip("#")
    r, g, b = h[0:2], h[2:4], h[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def ass_time(seconds: float) -> str:
    cs = max(0, round(seconds * 100))
    h, rem = divmod(cs, 360000)
    m, rem = divmod(rem, 6000)
    s, cs = divmod(rem, 100)
    return f"{h}:{m:02d}:{s:02d}.{cs:02d}"


def ass_escape(text: str) -> str:
    """Neutralise override-tag braces and turn newlines into ASS line breaks."""
    return text.replace("\\", "").replace("{", "(").replace("}", ")").replace("\r", "").replace("\n", "\\N")


def group_words(words: list[WordTiming], per_caption: int, max_gap: float = 0.4) -> list[list[WordTiming]]:
    """Chunk words into short on-screen captions; also break on long pauses and sentence ends."""
    groups: list[list[WordTiming]] = []
    for w in words:
        prev = groups[-1] if groups else None
        if (
            prev
            and len(prev) < per_caption
            and w.start - prev[-1].end <= max_gap
            and not prev[-1].text.rstrip().endswith((".", "!", "?"))
        ):
            prev.append(w)
        else:
            groups.append([w])
    return groups


def build_ass(
    words: list[WordTiming],
    style: Style,
    *,
    total_duration: float,
    width: int = 1080,
    height: int = 1920,
    offset: float = 0.0,
    title: str = "",
    credit: str = "",
    cards: list[Card] | None = None,
    card_scale: float = 1.15,
) -> str:
    """Return the full .ass text. `offset` shifts word timings (voiceover start delay)."""
    bold = -1 if style.bold else 0
    side = 80

    def style_line(name, font, size, primary, secondary, outline, align, margin_v, outline_w):
        return (
            f"Style: {name},{font},{size},{primary},{secondary},{outline},&H80000000,"
            f"{bold},0,0,0,100,100,0,0,1,{outline_w},0,{align},{side},{side},{margin_v},1"
        )

    white = ass_color(style.text_color)
    hi = ass_color(style.highlight_color)
    edge = ass_color(style.outline_color)
    lines = [
        "[Script Info]",
        "ScriptType: v4.00+",
        f"PlayResX: {width}",
        f"PlayResY: {height}",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "",
        "[V4+ Styles]",
        "Format: Name,Fontname,Fontsize,PrimaryColour,SecondaryColour,OutlineColour,BackColour,"
        "Bold,Italic,Underline,StrikeOut,ScaleX,ScaleY,Spacing,Angle,BorderStyle,Outline,Shadow,"
        "Alignment,MarginL,MarginR,MarginV,Encoding",
        # In karaoke, SecondaryColour is the not-yet-spoken colour, PrimaryColour the spoken one.
        style_line("Caption", style.font, style.font_size, hi, white, edge, 2, style.caption_margin_v, style.outline),
        style_line("Title", style.font, style.title_font_size, white, white, edge, 8, 230, max(style.outline - 2, 3)),
        style_line("Credit", style.font, 38, white, white, edge, 2, 380, 3),
        style_line("Card", style.font, round(style.font_size * card_scale), hi, hi, edge, 5, 0, style.outline),
        "",
        "[Events]",
        "Format: Layer,Start,End,Style,Name,MarginL,MarginR,MarginV,Effect,Text",
    ]

    end_all = ass_time(total_duration)
    if title.strip():
        lines.append(f"Dialogue: 0,{ass_time(0)},{end_all},Title,,0,0,0,,{ass_escape(title.strip())}")
    if credit.strip():
        lines.append(f"Dialogue: 0,{ass_time(0)},{end_all},Credit,,0,0,0,,{ass_escape(credit.strip())}")

    for card in cards or []:
        if not card.text.strip() or card.end - card.start < 0.2:
            continue
        # Pop in from 70% size with a short fade; \\fad and \\t are ASS override tags.
        pop = "{\\fad(110,110)\\fscx70\\fscy70\\t(0,170,\\fscx100\\fscy100)}"
        text = ass_escape(card.text.strip().upper() if style.uppercase else card.text.strip())
        lines.append(f"Dialogue: 2,{ass_time(card.start)},{ass_time(min(card.end, total_duration))},Card,,0,0,0,,{pop}{text}")

    groups = group_words(words, style.words_per_caption)
    for i, group in enumerate(groups):
        start = group[0].start + offset
        hold_until = group[-1].end + offset + 0.15
        if i + 1 < len(groups):
            hold_until = min(hold_until, groups[i + 1][0].start + offset)
        end = min(max(hold_until, start + 0.1), total_duration)
        parts = []
        for j, w in enumerate(group):
            # Each word's \k span runs until the next word starts, so there are no dead gaps.
            nxt = group[j + 1].start if j + 1 < len(group) else w.end
            cs = max(1, round((nxt - w.start) * 100))
            text = ass_escape(w.text.upper() if style.uppercase else w.text)
            parts.append(f"{{\\k{cs}}}{text}")
        lines.append(f"Dialogue: 1,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{' '.join(parts)}")
    return "\n".join(lines) + "\n"
