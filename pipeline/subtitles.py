"""Генерация ASS-субтитров: пословная подсветка «караоке» или обычные строки."""
from __future__ import annotations

import logging
from pathlib import Path

from .config import Config

LOG = logging.getLogger("shorts")


def _ts(t: float) -> str:
    t = max(0.0, t)
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = t % 60
    return f"{h:d}:{m:02d}:{s:05.2f}"


def _escape(text: str) -> str:
    return (text or "").replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", " ")


def _bgr(color: str) -> str:
    """'&H00FFFFFF' -> '&HFFFFFF&' (формат для \\1c)."""
    c = color.replace("&H", "").replace("&", "").strip()
    return f"&H{c[-6:]}&"


def _group_lines(words: list[dict], max_chars: int, max_dur: float = 3.6) -> list[list[dict]]:
    lines: list[list[dict]] = []
    cur: list[dict] = []
    for w in words:
        text_len = sum(len(x["word"]) + 1 for x in cur) + len(w["word"])
        dur = (w["end"] - cur[0]["start"]) if cur else 0.0
        if cur and (text_len > max_chars or dur > max_dur):
            lines.append(cur)
            cur = []
        cur.append(w)
    if cur:
        lines.append(cur)
    return lines


def _wrap_banner(text: str, max_chars: int, *, uppercase: bool = False) -> str:
    """Разбить текст верхней надписи-контекста на строки по max_chars символов."""
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    if uppercase:
        cleaned = cleaned.upper()
    max_chars = max(8, int(max_chars or 20))
    lines: list[str] = []
    cur: list[str] = []
    for raw_word in cleaned.split(" "):
        word = _escape(raw_word)
        cur_len = sum(len(x) + 1 for x in cur) + len(word)
        if cur and cur_len > max_chars:
            lines.append(" ".join(cur))
            cur = []
        cur.append(word)
    if cur:
        lines.append(" ".join(cur))
    return r"\N".join(lines)


def build_ass(words: list[dict], cfg: Config, out: Path, *, clip_start: float = 0.0,
              clip_duration: float | None = None, banner_text: str | None = None) -> Path:
    """Слова с абсолютными временами + опциональный верхний баннер -> файл .ass."""
    st = cfg.subtitles
    bn = cfg.banner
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
Style: Banner,{bn.font},{bn.font_size},{bn.color},{bn.color},&H00000000,&H80000000,{-1 if bn.bold else 0},0,0,0,100,100,0,0,1,{bn.outline},{bn.shadow},8,{bn.margin_h},{bn.margin_h},{bn.margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    local = [{"start": max(0.0, x["start"] - clip_start), "end": max(0.0, x["end"] - clip_start),
              "word": x["word"]} for x in words]
    local = [x for x in local if x["end"] > 0.0 and x["word"]]

    if bn.enabled and banner_text:
        wrapped = _wrap_banner(banner_text, bn.max_chars, uppercase=bn.uppercase)
        if wrapped:
            total_dur = clip_duration if (clip_duration and clip_duration > 0) else max((x["end"] for x in local), default=10.0)
            if bn.duration and bn.duration > 0:
                end_t = min(total_dur, float(bn.duration))
            else:
                end_t = total_dur
            end_t = max(0.5, end_t)
            events.append(f"Dialogue: 1,{_ts(0.0)},{_ts(end_t)},Banner,,0,0,0,,{{\\fad(120,300)}}{wrapped}")

    for line in _group_lines(local, st.max_chars):
        if st.style == "plain":
            txt = _escape(" ".join(x["word"] for x in line))
            if uppercase:
                txt = txt.upper()
            events.append(f"Dialogue: 0,{_ts(line[0]['start'])},{_ts(line[-1]['end'])},Cap,,0,0,0,,{txt}")
            continue

        for i, cur in enumerate(line):
            start = cur["start"]
            end = cur["end"] if i == len(line) - 1 else max(cur["end"], line[i + 1]["start"])
            if end - start < 0.04:
                end = start + 0.04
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
            events.append(f"Dialogue: 0,{_ts(start)},{_ts(end)},Cap,,0,0,0,,{txt}")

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
