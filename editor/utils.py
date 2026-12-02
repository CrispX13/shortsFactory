"""Общие утилиты: логирование, запуск процессов, поиск ffmpeg/yt-dlp, слаги."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

LOG = logging.getLogger("shorts")

VIDEO_EXTS = {".mp4", ".mkv", ".webm", ".mov", ".m4v", ".avi", ".ts", ".flv", ".wmv"}


class PipelineError(RuntimeError):
    """Ошибка шага конвейера (ожидаемая, с понятным текстом)."""


# ---------------------------------------------------------------- логирование
def setup_logging(logs_dir: Path, verbose: bool = False) -> None:
    logs_dir.mkdir(parents=True, exist_ok=True)
    try:  # консоль Windows легко падает на юникоде
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    for h in list(root.handlers):
        root.removeHandler(h)

    fmt = logging.Formatter("%(asctime)s  %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.addHandler(sh)

    fh = logging.FileHandler(logs_dir / "pipeline.log", encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)

    # сторонние библиотеки сыплют HTTP-подробностями на INFO
    for noisy in ("httpx", "httpcore", "urllib3", "huggingface_hub", "filelock", "openai", "googleapiclient"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# ---------------------------------------------------------------- процессы
def run(cmd, *, cwd: Path | str | None = None, timeout: float | None = None,
        check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    cmd = [str(c) for c in cmd]
    LOG.debug("$ %s", " ".join(cmd))
    res = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        timeout=timeout,
        check=False,
        capture_output=capture,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and res.returncode != 0:
        tail = (((res.stdout or "") if capture else "") + ((res.stderr or "") if capture else ""))[-2000:]
        raise PipelineError(f"команда завершилась с кодом {res.returncode}: {Path(cmd[0]).name}\n{tail}")
    return res


# ---------------------------------------------------------------- cuda dll
def ensure_nvidia_dlls() -> None:
    """ctranslate2 на Windows ищет cuBLAS/cuDNN — добавляем пути из venv в PATH."""
    if os.name != "nt":
        return
    base = Path(sys.prefix) / "Lib" / "site-packages" / "nvidia"
    if not base.exists():
        return
    for sub in ("cublas", "cudnn", "cuda_nvrtc", "cuda_runtime"):
        d = base / sub / "bin"
        if not d.exists():
            continue
        s = str(d)
        if s.lower() not in os.environ.get("PATH", "").lower():
            os.environ["PATH"] = s + os.pathsep + os.environ.get("PATH", "")
        try:
            os.add_dll_directory(s)
        except Exception:
            pass


# ---------------------------------------------------------------- инструменты
class Tools:
    """Пути к ffmpeg / ffprobe / yt-dlp и их возможности."""

    def __init__(self, ffmpeg: str, ffprobe: str, ytdlp: list[str], encoders: str = ""):
        self.ffmpeg = ffmpeg
        self.ffprobe = ffprobe
        self.ytdlp = ytdlp
        self.encoders = encoders

    @classmethod
    def discover(cls, tools_dir: Path, cfg: dict | None = None) -> "Tools":
        cfg = cfg or {}
        ffmpeg = cfg.get("ffmpeg_path")
        candidates: list[Path] = []
        if ffmpeg:
            candidates.append(Path(ffmpeg))
        w = shutil.which("ffmpeg")
        if w:
            candidates.append(Path(w))
        if tools_dir.exists():
            candidates += sorted(tools_dir.glob("**/bin/ffmpeg.exe"))
            candidates += sorted(tools_dir.glob("**/ffmpeg.exe"))

        ff = next((c for c in candidates if c.exists()), None)
        if ff is None:
            raise PipelineError(
                "ffmpeg не найден. Положите сборку в папку tools/ "
                "(нужен файл .../bin/ffmpeg.exe) или укажите tools.ffmpeg_path в config.yaml"
            )
        probe = ff.with_name("ffprobe.exe")
        if not probe.exists():
            probe = ff.with_name("ffprobe")
        if not probe.exists():
            probe = Path(shutil.which("ffprobe") or "")

        # yt-dlp из venv или PATH, затем запасной запуск Python-модуля.
        exe = Path(sys.executable).with_name("yt-dlp.exe")
        if not exe.exists():
            exe = Path(sys.executable).with_name("yt-dlp")
        installed = str(exe) if exe.is_file() else shutil.which("yt-dlp")
        ytdlp = [installed] if installed else [sys.executable, "-m", "yt_dlp"]

        enc = ""
        try:
            enc = run([str(ff), "-hide_banner", "-encoders"]).stdout or ""
        except Exception:
            pass
        return cls(str(ff), str(probe), ytdlp, enc)

    def has_nvenc(self) -> bool:
        return "h264_nvenc" in self.encoders


# ---------------------------------------------------------------- ffprobe
def ffprobe_info(probe: str, path: Path) -> dict:
    res = run([probe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", path])
    try:
        return json.loads(res.stdout or "{}")
    except json.JSONDecodeError:
        return {}


def media_duration(info: dict) -> float:
    try:
        return float(info.get("format", {}).get("duration") or 0.0)
    except (TypeError, ValueError):
        return 0.0


def has_audio(info: dict) -> bool:
    return any(s.get("codec_type") == "audio" for s in info.get("streams", []))


# ---------------------------------------------------------------- мелочи
def fmt_time(sec: float) -> str:
    sec = max(0.0, float(sec))
    m, s = divmod(int(sec), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "c",
    "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu",
    "я": "ya",
}


def slugify(text: str, limit: int = 48) -> str:
    text = (text or "").lower()
    out = []
    for ch in text:
        if ch in _TRANSLIT:
            out.append(_TRANSLIT[ch])
        elif ch.isascii() and (ch.isalnum() or ch in " -_"):
            out.append(ch)
        else:
            out.append(" ")
    s = re.sub(r"[^a-z0-9]+", "-", "".join(out)).strip("-")
    return (s[:limit].rstrip("-")) or "clip"


def human_size(num: float) -> str:
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if num < 1024:
            return f"{num:.0f} {unit}"
        num /= 1024
    return f"{num:.1f} ТБ"
