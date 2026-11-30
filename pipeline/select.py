"""Выбор самых интересных фрагментов: LLM (по транскрипту) или эвристика."""
from __future__ import annotations

import json
import logging
import os
import re

from .config import Config
from .utils import PipelineError

LOG = logging.getLogger("shorts")

STRONG_END = re.compile(r"[.!?…]+$")


# ------------------------------------------------------------------ общее
def build_words(transcript: dict) -> list[dict]:
    """Плоский список слов с абсолютными временами."""
    words: list[dict] = []
    for seg in transcript.get("segments", []):
        if seg.get("words"):
            words.extend(seg["words"])
        else:  # нет словесных тайм-кодов — режем сегмент пропорционально словам
            text = (seg.get("text") or "").split()
            if not text:
                continue
            dur = max(0.2, float(seg["end"]) - float(seg["start"]))
            step = dur / len(text)
            for i, w in enumerate(text):
                words.append({"start": seg["start"] + i * step,
                              "end": seg["start"] + (i + 1) * step, "word": w})
    return [w for w in words if w.get("word")]


def chunk_speech(words: list[dict], max_dur: float = 7.0, max_chars: int = 120) -> list[dict]:
    """Склеить слова в смысловые куски по паузам и знакам препинания."""
    chunks: list[dict] = []
    cur: list[dict] = []
    for i, w in enumerate(words):
        if cur:
            gap = w["start"] - cur[-1]["end"]
            dur = w["end"] - cur[0]["start"]
            chars = sum(len(x["word"]) + 1 for x in cur)
            if gap > 0.55 or dur > max_dur or chars > max_chars:
                chunks.append(_mk(cur))
                cur = []
        cur.append(w)
        if STRONG_END.search(w["word"] or ""):
            chunks.append(_mk(cur))
            cur = []
    if cur:
        chunks.append(_mk(cur))
    return chunks


def _mk(words: list[dict]) -> dict:
    return {
        "start": words[0]["start"],
        "end": words[-1]["end"],
        "text": " ".join(w["word"] for w in words),
        "words": words,
    }


# ------------------------------------------------------------------ эвристика
def _heuristic_scores(chunks: list[dict], cfg: Config, duration: float) -> list[dict]:
    hooks = [h.lower() for h in cfg.select.hooks]
    for c in chunks:
        dur = max(0.5, c["end"] - c["start"])
        words = len(c["words"])
        density = words / dur                       # слов в секунду
        text = c["text"].lower()
        hook_hits = sum(1 for h in hooks if h in text)
        numbers = len(re.findall(r"\d", text))
        question = 1 if "?" in text else 0
        c["score"] = density * 8 + hook_hits * 6 + min(numbers, 6) * 1.2 + question * 4
    return chunks


def select_heuristic(cfg: Config, transcript: dict) -> list[dict]:
    duration = float(transcript.get("duration") or 0.0)
    words = build_words(transcript)
    if not words:
        return []
    chunks = _heuristic_scores(chunk_speech(words), cfg, duration)

    lo = min(cfg.clip.skip_first_seconds, max(0.0, duration * 0.1))
    hi = max(lo, duration - cfg.clip.skip_last_seconds)

    candidates: list[dict] = []
    for i in range(len(chunks)):
        acc: list[dict] = []
        for j in range(i, len(chunks)):
            acc.append(chunks[j])
            dur = acc[-1]["end"] - acc[0]["start"]
            if dur > cfg.clip.max_seconds:
                break
            if dur >= cfg.clip.min_seconds:
                if acc[0]["start"] < lo or acc[-1]["end"] > hi:
                    continue
                score = sum(c["score"] for c in acc) / (len(acc) ** 0.5)
                if dur > cfg.clip.target_seconds * 1.6:
                    score *= 0.85
                candidates.append({
                    "start": acc[0]["start"], "end": acc[-1]["end"],
                    "text": " ".join(c["text"] for c in acc),
                    "score": score, "words": [w for c in acc for w in c["words"]],
                })
    return _pick(cfg, candidates, duration, source="heuristic")


def _pick(cfg: Config, candidates: list[dict], duration: float, *, source: str) -> list[dict]:
    candidates.sort(key=lambda c: -c["score"])
    chosen: list[dict] = []
    for c in candidates:
        if len(chosen) >= cfg.clip.count:
            break
        if c["end"] - c["start"] < cfg.clip.min_seconds:
            continue
        if any(not (c["end"] + cfg.clip.min_gap < o["start"] or o["end"] + cfg.clip.min_gap < c["start"])
               for o in chosen):
            continue
        chosen.append(c)
    chosen.sort(key=lambda c: c["start"])
    out = []
    for c in chosen:
        start = max(0.0, c["start"] - cfg.clip.pad_start)
        end = min(duration or c["end"] + cfg.clip.pad_end, c["end"] + cfg.clip.pad_end)
        if end - start < cfg.clip.min_seconds:
            end = min(duration or start + cfg.clip.min_seconds, start + cfg.clip.min_seconds)
        out.append({"start": round(start, 2), "end": round(end, 2),
                    "score": round(float(c["score"]), 2), "text": c.get("text", ""),
                    "title": _auto_title(c.get("text", "")), "selection": source})
    return out


def _auto_title(text: str) -> str:
    """Заголовок без LLM: первая фраза, обрезанная по границе слова."""
    text = re.sub(r"\s+", " ", (text or "")).strip()
    if not text:
        return "Фрагмент"
    m = re.match(r"(.{12,80}?[.!?…])(\s|$)", text)
    phrase = m.group(1) if m else text
    if len(phrase) > 70:
        phrase = phrase[:70].rsplit(" ", 1)[0]
    phrase = phrase.strip(" ,.-—–:;")
    return (phrase[:1].upper() + phrase[1:]) if phrase else "Фрагмент"


# ------------------------------------------------------------------ LLM
PROMPT = """Ты — продюсер вирусных YouTube Shorts. Ниже расшифровка видео с тайм-кодами
строк в формате `START-END: текст` (время в секундах).

Выбери {count} лучших фрагментов для коротких вертикальных роликов.

Требования:
- длительность каждого фрагмента от {min_s} до {max_s} секунд;
- фрагмент начинается и заканчивается на границе фразы (не обрывай слово);
- внутри должна быть цельная мысль: крючок/вопрос/инсайт/яркая история/цифра/конфликт;
- фрагменты не пересекаются друг с другом;
- не бери вступление, рекламу, прощания и «подписывайтесь на канал»;
- не выдумывай содержания, которого нет в тексте.

Для каждого фрагмента придумай:
- title: короткий цепляющий заголовок (до 70 символов, без кликбейта-обмана);
- description: 1-2 предложения для описания ролика + 3-5 хештегов через пробел;
- hook: почему это зацепит зрителя (одно предложение);
- score: 0-100, насколько фрагмент вирусный.

Ответ строго JSON без пояснений:
{{"clips": [{{"start": 12.4, "end": 45.0, "title": "...", "description": "...", "hook": "...", "score": 87}}]}}

Расшифровка:
{transcript}
"""


def _render_transcript_for_llm(transcript: dict, max_chars: int = 24000) -> str:
    lines = []
    for seg in transcript.get("segments", []):
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"{seg['start']:.1f}-{seg['end']:.1f}: {text}")
    body = "\n".join(lines)
    if len(body) > max_chars:  # режем по времени, а не по середине строки
        keep = max_chars // 2
        body = body[:keep] + "\n…[середина расшифровки опущена]…\n" + body[-keep:]
    return body


def select_llm(cfg: Config, transcript: dict, *, attempt: int = 1) -> list[dict]:
    from openai import OpenAI

    api_key = os.environ.get(cfg.select.api_key_env or "")
    if not api_key:
        raise PipelineError(f"нет переменной окружения {cfg.select.api_key_env} — LLM-выбор недоступен")

    client = OpenAI(api_key=api_key, base_url=cfg.select.base_url or None)
    prompt = PROMPT.format(
        count=cfg.clip.count,
        min_s=int(cfg.clip.min_seconds),
        max_s=int(cfg.clip.max_seconds),
        transcript=_render_transcript_for_llm(transcript),
    )
    LOG.info("запрос к LLM (%s / %s)…", cfg.select.base_url, cfg.select.model)
    resp = client.chat.completions.create(
        model=cfg.select.model,
        messages=[
            {"role": "system", "content": "Ты продюсер коротких вертикальных видео. Отвечаешь только JSON."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.7,
        response_format={"type": "json_object"},
        timeout=cfg.select.timeout,
    )
    raw = (resp.choices[0].message.content or "").strip()
    data = _parse_json(raw)
    duration = float(transcript.get("duration") or 0.0)
    clips = []
    for c in data.get("clips") or []:
        try:
            start, end = float(c["start"]), float(c["end"])
        except (KeyError, TypeError, ValueError):
            continue
        start = max(0.0, start)
        end = min(duration or end, end)
        if end - start < cfg.clip.min_seconds * 0.7 or end - start > cfg.clip.max_seconds + 5:
            continue
        clips.append({
            "start": round(start, 2), "end": round(end, 2),
            "score": float(c.get("score") or 0),
            "title": (c.get("title") or "").strip()[:95] or _auto_title(c.get("text", "")),
            "description": (c.get("description") or "").strip(),
            "hook": (c.get("hook") or "").strip(),
            "selection": "llm",
        })
    if not clips:
        raise PipelineError("LLM вернул пустой список фрагментов")
    clips.sort(key=lambda c: -c["score"])
    clips = clips[: cfg.clip.count]
    clips.sort(key=lambda c: c["start"])
    LOG.info("LLM выбрал %d фрагментов", len(clips))
    return clips


def _parse_json(text: str) -> dict:
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```\w*", "", text).strip("` \n")
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise PipelineError(f"не удалось разобрать JSON от LLM: {text[:300]}")


# ------------------------------------------------------------------ вход
def select_clips(cfg: Config, transcript: dict) -> list[dict]:
    provider = (cfg.select.provider or "heuristic").lower()
    if provider in ("llm", "openai", "deepseek", "api"):
        try:
            clips = select_llm(cfg, transcript)
            if clips:
                return clips
        except Exception as e:
            LOG.warning("LLM-выбор не удался (%s) — падаю на эвристику", e)
    clips = select_heuristic(cfg, transcript)
    LOG.info("эвристика выбрала %d фрагментов", len(clips))
    return clips
