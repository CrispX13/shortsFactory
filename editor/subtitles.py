"""Генерация ASS-субтитров: пословная подсветка «караоке» или обычные строки."""
from __future__ import annotations

import logging
import textwrap
from pathlib import Path

from .config import Config

LOG = logging.getLogger("shorts")


def _ts(t: float) -> str:
    h, remainder = divmod(round(max(0.0, t) * 100), 360000)
    m, remainder = divmod(remainder, 6000)
    s, cs = divmod(remainder, 100)
    return f"{h:d}:{m:02d}:{s:02d}.{cs:02d}"


def _escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def _bgr(color: str) -> str:
    """'&H00FFFFFF' -> '&HFFFFFF&' (формат для \\1c)."""
    c = color.replace("&H", "").replace("&", "").strip()
    return f"&H{c[-6:]}&"


def _group_lines(words: list[dict], max_chars: int, max_dur: float = 3.6, *,
                 max_words: int = 0) -> list[list[dict]]:
    lines: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        text_len = sum(len(x["word"]) + 1 for x in cur) + len(w["word"])
        dur = (w["end"] - cur[0]["start"]) if cur else 0.0
        gap = w["start"] - cur[-1]["end"] if cur else 0.0
        if cur and (text_len > max_chars or dur > max_dur or gap > 0.55
                    or (max_words > 0 and len(cur) >= max_words)):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def build_ass(words: list[dict], cfg: Config, out: Path, *, clip_start: float = 0.0,
              stacked: list[tuple[float, float]] | None = None) -> Path:
    """Слова с абсолютными временами -> файл .ass с локальными (0 = начало клипа)."""
    st = cfg.subtitles
    w = cfg.render.width
    h = cfg.render.height
    uppercase = st.uppercase

    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{st.font},{st.font_size},{st.color},{st.highlight},&H00000000,&H80000000,{-1 if st.bold else 0},0,0,0,100,100,0,0,1,{st.outline},{st.shadow},2,{st.margin_h},{st.margin_h},{st.margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    if st.banner.strip() and st.banner_seconds > 0:
        title = r"\N".join(_escape(line) for line in textwrap.wrap(st.banner.strip(), width=28))
        position = f"{{\\an8\\pos({w // 2},{round(h * 0.09)})\\fs{round(w * 0.052)}\\1c&HFFFFFF&}}"
        events.append(f"Dialogue: 1,0:00:00.00,{_ts(st.banner_seconds)},Cap,,0,0,0,,{position}{title}")
    seam = f"{{\\pos({w // 2},{round(h * 0.52)})}}"

    def caption(start: float, end: float, text: str) -> None:
        spans = [start, *(edge for pair in (stacked or []) for edge in pair if start < edge < end), end]
        for a, b in zip(spans, spans[1:]):
            if _ts(a) == _ts(b):
                continue
            centered = any(lo <= (a + b) / 2 < hi for lo, hi in (stacked or []))
            events.append(f"Dialogue: 0,{_ts(a)},{_ts(b)},Cap,,0,0,0,,{seam if centered else ''}{text}")

    local = [{"start": max(0.0, x["start"] - clip_start), "end": max(0.0, x["end"] - clip_start),
              "word": x["word"]} for x in words]
    local = [x for x in local if x["end"] > 0.0 and x["word"].strip() not in ("", "—", "–", "-")]

    lines = _group_lines(local, st.max_chars, max_words=st.max_words)
    for line_index, line in enumerate(lines):
        next_line = lines[line_index + 1][0]["start"] if line_index + 1 < len(lines) else float("inf")
        if st.style == "plain":
            txt = _escape(" ".join(x["word"] for x in line))
            if uppercase:
                txt = txt.upper()
            end = min(line[-1]["end"], next_line)
            if end > line[0]["start"]:
                caption(line[0]["start"], end, txt)
            continue

        for i, cur in enumerate(line):
            start = cur["start"]
            end = max(cur["end"], start + 0.04)
            if i + 1 < len(line):
                next_start = line[i + 1]["start"]
                end = min(max(end, next_start - 0.10), next_start)
            else:
                end = min(end, next_line)
            if _ts(end) == _ts(start) or end < start:
                continue
            parts = []
            for j, x in enumerate(line):
                word = _escape(x["word"])
                if uppercase:
                    word = word.upper()
                if j == i:
                    parts.append(f"{{\\1c{_bgr(st.highlight)}}}{word}{{\\1c{_bgr(st.color)}}}")
                else:
                    parts.append(word)
            txt = " ".join(parts)
            caption(start, end, txt)

    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(header + "\n".join(events) + "\n", encoding="utf-8")
    LOG.debug("субтитры: %s (%d событий)", out.name, len(events))
    return out


def words_for_clip(transcript: dict, start: float, end: float) -> list[dict]:
    from .select import build_words

    out = []
    for w in build_words(transcript):
        if w["end"] <= start or w["start"] >= end:
            continue
        out.append({"start": max(start, w["start"]), "end": min(end, w["end"]), "word": w["word"]})
    return out
