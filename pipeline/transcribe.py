"""Расшифровка речи: faster-whisper локально (GPU/CPU) или OpenAI Whisper API."""
from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path

import numpy as np

# Xet-загрузчик HuggingFace на части сетей «задыхается» (30 КБ/с);
# обычный HTTPS-CDN отдаёт в десятки раз быстрее.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")

from .config import Config
from .utils import PipelineError, Tools, ensure_nvidia_dlls, media_duration, ffprobe_info, run

LOG = logging.getLogger("shorts")

_MODELS: dict[tuple, object] = {}

# Репозитории CTranslate2-моделей на HuggingFace
REPOS = {
    "tiny": "Systran/faster-whisper-tiny",
    "base": "Systran/faster-whisper-base",
    "small": "Systran/faster-whisper-small",
    "medium": "Systran/faster-whisper-medium",
    "large-v2": "Systran/faster-whisper-large-v2",
    "large-v3": "Systran/faster-whisper-large-v3",
    "large-v3-turbo": "deepdml/faster-whisper-large-v3-turbo-ct2",
    "turbo": "deepdml/faster-whisper-large-v3-turbo-ct2",
}
JSON_VOCAB_MODELS = {"large-v3", "large-v3-turbo", "turbo"}


def _model_files(name: str) -> tuple[str, ...]:
    vocab = ("preprocessor_config.json", "vocabulary.json") if name in JSON_VOCAB_MODELS else ("vocabulary.txt",)
    return ("config.json", "tokenizer.json", *vocab, "model.bin")


# ------------------------------------------------------------------ модель
def model_dir(cfg: Config, name: str | None = None) -> Path:
    return cfg.data / "models" / f"faster-whisper-{name or cfg.transcribe.model}"


def _model_file_ready(path: Path) -> bool:
    minimum = 50 * 1024 * 1024 if path.name == "model.bin" else 0
    return path.is_file() and path.stat().st_size > minimum


def _model_ready(path: Path, name: str) -> bool:
    return all(_model_file_ready(path / filename) for filename in _model_files(name))


def download_model(cfg: Config, name: str | None = None, *, visible: bool = True) -> Path | None:
    """Скачать модель напрямую с CDN HuggingFace (curl, с докачкой).

    Штатный загрузчик huggingface_hub на части сетей уходит в xet-канал и падает
    до 30 КБ/с; прямой resolve/main отдаёт в разы быстрее.
    """
    name = name or cfg.transcribe.model
    repo = REPOS.get(name)
    if not repo:
        return None
    dest = model_dir(cfg, name)
    dest.mkdir(parents=True, exist_ok=True)
    if _model_ready(dest, name):
        LOG.info("модель уже скачана: %s", dest)
        return dest

    base = f"https://huggingface.co/{repo}/resolve/main"
    curl = shutil.which("curl") or "curl"
    LOG.info("скачиваю модель %s, один раз…", name)
    for fname in _model_files(name):
        target = dest / fname
        if _model_file_ready(target):
            continue
        partial = target.with_name(fname + ".part")
        url = f"{base}/{fname}"
        for attempt in (1, 2, 3):
            cmd = [curl, "-L", "--fail", "--retry", "2", "--retry-delay", "3",
                   "--connect-timeout", "20", "-o", str(partial)]
            if partial.is_file() and partial.stat().st_size > 0:
                cmd += ["-C", "-"]
            cmd.append(url)
            res = run(cmd, capture=not visible, check=False, timeout=7200)
            if res.returncode == 0 and partial.is_file() and partial.stat().st_size > 0:
                partial.replace(target)
                break
            if res.returncode in (22, 33):
                partial.unlink(missing_ok=True)
            LOG.warning("файл %s: попытка %d не удалась (curl %s)", fname, attempt, res.returncode)
        if not _model_file_ready(target):
            raise PipelineError(f"не удалось скачать {fname} модели {name} в {dest}")
    LOG.info("модель готова: %s (%.1f ГБ)", dest.name,
             sum(p.stat().st_size for p in dest.glob("*")) / 1e9)
    return dest


def _model_ref(cfg: Config) -> str:
    d = model_dir(cfg)
    if _model_ready(d, cfg.transcribe.model):
        return str(d)
    return cfg.transcribe.model  # запасной путь: пусть решает huggingface_hub


# ------------------------------------------------------------------ аудио
def extract_audio(tools: Tools, video: Path, out_s16: Path, *, start: float | None = None,
                  duration: float | None = None) -> Path:
    """Извлечь 16 кГц моно PCM (s16le) — без PyAV, только ffmpeg."""
    out_s16.parent.mkdir(parents=True, exist_ok=True)
    cmd = [tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error"]
    if start:
        cmd += ["-ss", f"{start:.3f}"]
    cmd += ["-i", str(video)]
    if duration:
        cmd += ["-t", f"{duration:.3f}"]
    cmd += ["-vn", "-ac", "1", "-ar", "16000", "-f", "s16le", "-c:a", "pcm_s16le", str(out_s16)]
    run(cmd)
    return out_s16


def _load_pcm(path: Path) -> np.ndarray:
    return np.fromfile(str(path), dtype=np.int16).astype(np.float32) / 32768.0


# ------------------------------------------------------------------ faster-whisper
def _pick_device(cfg: Config) -> tuple[str, str]:
    device = (cfg.transcribe.device or "auto").lower()
    if device == "auto":
        device = "cuda"
        try:
            import ctranslate2
            if ctranslate2.get_cuda_device_count() < 1:
                device = "cpu"
        except Exception:
            device = "cpu"
    compute = cfg.transcribe.compute_type or ("float16" if device == "cuda" else "int8")
    return device, compute


def _whisper_model(cfg: Config, *, cpu_only: bool = False):
    ensure_nvidia_dlls()
    from faster_whisper import WhisperModel

    device, compute = ("cpu", "int8") if cpu_only else _pick_device(cfg)
    ref = _model_ref(cfg)
    key = (ref, device, compute)
    if key in _MODELS:
        return _MODELS[key]

    def _load(dev: str, ct: str):
        LOG.info("загружаю модель %s (%s, %s)…", cfg.transcribe.model, dev, ct)
        return WhisperModel(ref, device=dev, compute_type=ct)

    try:
        model = _load(device, compute)
    except Exception as e:
        if device != "cpu":
            LOG.warning("GPU-инференс не поднялся (%s) — перехожу на CPU/int8", e)
            device, compute = "cpu", "int8"
            key = (ref, device, compute)
            model = _load(device, compute)
        else:
            raise
    _MODELS[key] = model
    return model


def _words_from_segments(segments) -> list[dict]:
    out = []
    for seg in segments:
        text = (seg.text or "").strip()
        words = [{"start": round(w.start, 3), "end": round(w.end, 3), "word": w.word.strip()}
                 for w in (seg.words or []) if w.word and w.word.strip()]
        out.append({
            "start": round(seg.start, 3),
            "end": round(seg.end, 3),
            "text": text,
            "words": words,
        })
    return out


def _transcribe_local(cfg: Config, tools: Tools, video: Path, work: Path, *,
                      progress: Callable[[float, float], None] | None = None) -> dict:
    download_model(cfg)
    model = _whisper_model(cfg)
    pcm = extract_audio(tools, video, work / "audio.s16")
    audio = _load_pcm(pcm)
    if audio.size == 0:
        raise PipelineError("дорожка пустая — в видео нет звука?")

    params = dict(
        language=cfg.transcribe.language or None,
        beam_size=cfg.transcribe.beam_size,
        word_timestamps=True,
        condition_on_previous_text=False,
        vad_filter=cfg.transcribe.vad,
    )
    def recognize(current):
        segments, info = current.transcribe(audio, **params)
        next_update = 60.0
        next_report = 0.0
        words = []
        for segment in segments:
            words.extend(_words_from_segments((segment,)))
            if progress and segment.end >= next_report:
                progress(segment.end, info.duration)
                next_report = segment.end + 4
            if segment.end >= next_update:
                LOG.info("расшифровано: %.0f из %.0f с", segment.end, info.duration)
                next_update = segment.end + 60
        return words, info

    try:
        segs, info = recognize(model)
    except Exception as e:
        if model.model.device == "cuda":
            LOG.warning("GPU-инференс остановился (%s) — повтор на CPU/int8", e)
            model = _whisper_model(cfg, cpu_only=True)
            try:
                segs, info = recognize(model)
            except Exception:
                if not params["vad_filter"]:
                    raise
                LOG.warning("повтор на CPU без VAD")
                params["vad_filter"] = False
                segs, info = recognize(model)
        elif params.get("vad_filter"):
            LOG.warning("распознавание с VAD не сработало (%s) — повтор без него", e)
            params["vad_filter"] = False
            segs, info = recognize(model)
        else:
            raise
    return {
        "engine": "faster-whisper",
        "model": cfg.transcribe.model,
        "language": getattr(info, "language", None) or cfg.transcribe.language,
        "duration": float(getattr(info, "duration", 0.0) or 0.0),
        "segments": segs,
    }


# ------------------------------------------------------------------ OpenAI API
def _transcribe_openai(cfg: Config, tools: Tools, video: Path, work: Path) -> dict:
    from openai import OpenAI

    api_key = os.environ.get(cfg.transcribe.openai_api_key_env or "OPENAI_API_KEY")
    if not api_key:
        raise PipelineError(f"нет переменной окружения {cfg.transcribe.openai_api_key_env} для OpenAI Whisper API")
    client = OpenAI(api_key=api_key, base_url=cfg.transcribe.openai_base_url or None)

    info = ffprobe_info(tools.ffprobe, video)
    total = media_duration(info)
    chunk = 600.0
    segments: list[dict] = []
    lang = cfg.transcribe.language

    offset = 0.0
    idx = 0
    while offset < max(total, 0.001):
        part = work / f"api_{idx:03d}.flac"
        run([tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{offset:.3f}",
             "-i", str(video), "-t", f"{chunk:.3f}", "-vn", "-ac", "1", "-ar", "16000",
             "-c:a", "flac", str(part)])
        with open(part, "rb") as f:
            resp = client.audio.transcriptions.create(
                model="whisper-1", file=f, response_format="verbose_json",
                timestamp_granularities=["segment"], language=lang or None,
            )
        data = resp.model_dump() if hasattr(resp, "model_dump") else resp
        lang = lang or data.get("language")
        for s in data.get("segments") or []:
            segments.append({
                "start": round(float(s["start"]) + offset, 3),
                "end": round(float(s["end"]) + offset, 3),
                "text": (s.get("text") or "").strip(),
                "words": [],
            })
        part.unlink(missing_ok=True)
        offset += chunk
        idx += 1

    return {
        "engine": "openai-whisper-1",
        "model": "whisper-1",
        "language": lang,
        "duration": total,
        "segments": segments,
        "note": "OpenAI API не отдаёт точные тайм-коды слов — субтитры будут построчными",
    }


def ensure_model(cfg: Config, *, visible: bool = True) -> str:
    """Скачать/загрузить модель заранее (первый запуск качает ~3 ГБ)."""
    download_model(cfg, visible=visible)
    _whisper_model(cfg)
    return f"модель {cfg.transcribe.model} готова: {model_dir(cfg)}"


# ------------------------------------------------------------------ вход
def transcribe(cfg: Config, tools: Tools, video: Path, *, force: bool = False,
               progress: Callable[[float, float], None] | None = None) -> dict:
    """Вернуть транскрипт (кэшируется в work/<video>/transcript.json)."""
    work = cfg.work / video.stem
    work.mkdir(parents=True, exist_ok=True)
    cache = work / "transcript.json"
    if cache.exists() and not force:
        try:
            data = json.loads(cache.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("segments"), list):
                LOG.info("транскрипт из кэша: %s", cache.name)
                return data
        except (UnicodeError, json.JSONDecodeError):
            LOG.warning("повреждён кэш расшифровки: %s", cache)

    LOG.info("расшифровка: %s", video.name)
    engine = (cfg.transcribe.engine or "faster-whisper").lower()
    if engine in ("openai", "api", "whisper-api"):
        data = _transcribe_openai(cfg, tools, video, work)
    else:
        data = _transcribe_local(cfg, tools, video, work, progress=progress)

    temp = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=work,
                                         delete=False, suffix=".tmp") as stream:
            temp = Path(stream.name)
            json.dump(data, stream, ensure_ascii=False, indent=1)
        temp.replace(cache)
    finally:
        if temp:
            temp.unlink(missing_ok=True)
    words = sum(len(s["words"]) for s in data["segments"])
    LOG.info("расшифровка готова: %d фрагментов, %d слов, язык %s",
             len(data["segments"]), words, data.get("language"))
    return data
