"""Выбор самых интересных фрагментов: LLM (по транскрипту) или эвристика."""
from __future__ import annotations

import json
import logging
import math
import os
import re

from .config import Config
from .utils import PipelineError

LOG = logging.getLogger("shorts")

STRONG_END = re.compile(r"[.!?…]+[»”\"')]*$")
CONTEXT_START = re.compile(
    r"^(?:в смысле|ну да|ага|угу|именно|понятно|ну вот|то есть|и потом|потому что|"
    r"и как|как вообще|а это|а он|а она|а они|"
    r"да\s*[,!.…]|нет\s*[,!.…])(?:\b|\s|$)", re.I,
)
PROMOTION = re.compile(
    r"промокод|рекламн\w* интеграци|ссылк\w* в описани|подписывайтесь на|"
    r"подписчик\w* на буст|"
    r"(?:поставь|поставьте) лайк", re.I,
)
CONCRETE_QUESTION = re.compile(
    r"\b(?:почему|зачем|когда|сколько|в первый раз|популярн\w*|узна[юе]т|"
    r"что случилось|в ч[её]м разница)\b", re.I,
)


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
    for w in words:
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
    text = re.sub(r"\s+([,.!?…:;»])", r"\1", " ".join(w["word"] for w in words))
    return {
        "start": words[0]["start"],
        "end": words[-1]["end"],
        "text": text,
        "words": words,
    }


# ------------------------------------------------------------------ эвристика
def _opening(chunk: dict, follows_pause: bool, hooks: list[str]) -> tuple[float, str]:
    text = chunk["text"].lstrip(" —–-\"«")
    words = len(re.findall(r"\w+", text))
    if words < 3 or CONTEXT_START.search(text):
        return -24, "Начало зависит от контекста"
    if "?" in text and chunk["end"] - chunk["start"] <= 7:
        bonus = 11 if CONCRETE_QUESTION.search(text) else 0
        return 21 + bonus, "Вопрос в первой реплике"
    if any(hook in text.lower() for hook in hooks):
        return 12, "Зацепка в первой реплике"
    return (5 if follows_pause else 0), "Самостоятельная реплика"


def select_heuristic(cfg: Config, transcript: dict) -> list[dict]:
    duration = float(transcript.get("duration") or 0.0)
    words = build_words(transcript)
    if not words:
        return []
    chunks = chunk_speech(words)
    hooks = [hook.lower() for hook in cfg.select.hooks]

    lo = min(cfg.clip.skip_first_seconds, max(0.0, duration * 0.1))
    hi = max(lo, duration - cfg.clip.skip_last_seconds)

    candidates: list[dict] = []
    for i, first in enumerate(chunks):
        start = first["start"]
        if start < lo:
            continue
        previous = chunks[i - 1] if i else None
        pause = not previous or start - previous["end"] >= 0.45
        opening, reason = _opening(first, pause, hooks)
        if previous and not pause and not STRONG_END.search(previous["text"]):
            opening -= 16
        words_in_window = 0
        silence = 0.0
        previous_end = start
        text_chunks = []
        promotion = False
        for j in range(i, len(chunks)):
            last = chunks[j]
            end = last["end"]
            dur = end - start
            if end > hi or dur > cfg.clip.max_seconds:
                break
            text_chunks.append(last["text"])
            words_in_window += len(last["words"])
            silence += max(0.0, last["start"] - previous_end - 1.4)
            previous_end = end
            promotion = promotion or bool(PROMOTION.search(last["text"]))
            if dur < cfg.clip.min_seconds or promotion:
                continue
            finish = 9 if STRONG_END.search(last["text"]) else -8
            if "?" in last["text"] or len(re.findall(r"\w+", last["text"])) < 2:
                finish -= 6
            density = min(words_in_window / dur, 4)
            distance = max(0.0, abs(dur - cfg.clip.target_seconds) - 6)
            score = 35 + opening + finish + density * 3 - distance * 0.55 - silence * 1.5
            candidates.append({"start": start, "end": end, "text": " ".join(text_chunks),
                               "score": score, "reason": reason})
    return _pick(cfg, candidates, duration, source="heuristic")


def _pick(cfg: Config, candidates: list[dict], duration: float, *, source: str) -> list[dict]:
    candidates.sort(key=lambda c: -c["score"])
    chosen: list[dict] = []
    for c in candidates:
        if len(chosen) >= cfg.clip.count:
            break
        length = c["end"] - c["start"]
        if not cfg.clip.min_seconds <= length <= cfg.clip.max_seconds:
            continue
        extra = cfg.clip.max_seconds - length
        start = max(0.0, c["start"] - min(cfg.clip.pad_start, extra / 2))
        end = min(duration or float("inf"), c["end"] + min(cfg.clip.pad_end, extra / 2))
        if any(not (end + cfg.clip.min_gap <= o["start"] or o["end"] + cfg.clip.min_gap <= start)
               for o in chosen):
            continue
        chosen.append({**c, "start": round(start, 3), "end": round(end, 3)})
    chosen.sort(key=lambda c: c["start"])
    return [{**c, "score": round(c["score"], 2), "selection": source,
             "title": c.get("title") or _auto_title(c.get("text", ""))}
            for c in chosen]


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
            score = float(c.get("score") or 0)
        except (KeyError, TypeError, ValueError):
            continue
        if not all(map(math.isfinite, (start, end, score))):
            continue
        start = max(0.0, start)
        end = min(duration or end, end)
        clips.append({
            "start": start, "end": end,
            "score": min(100, max(0, score)),
            "title": (c.get("title") or "").strip()[:95] or _auto_title(c.get("text", "")),
            "description": (c.get("description") or "").strip(),
            "hook": (c.get("hook") or "").strip(),
            "selection": "llm",
        })
    clips = _pick(cfg, clips, duration, source="llm")
    if not clips:
        raise PipelineError("LLM вернул пустой список фрагментов")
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
