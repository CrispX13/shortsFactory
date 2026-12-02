from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, Field, model_validator
from typing import Literal

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
INCOMING = ROOT / "incoming"
RESULTS = ROOT / "results"
for folder in (DATA, INCOMING, RESULTS):
    folder.mkdir(parents=True, exist_ok=True)
load_dotenv(ROOT / ".env")
# Plain HTTP downloads are more predictable on Windows networks than Xet.
os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


class Settings(BaseModel):
    provider: Literal["heuristic", "ollama", "openai"] = "heuristic"
    base_url: str = "http://127.0.0.1:11434"
    model: str = "qwen3:8b"
    api_key: str = ""
    asr_model: Literal["tiny", "base", "small", "medium", "large-v3", "turbo"] = "small"
    device: Literal["cpu", "cuda"] = "cpu"
    language: str = "auto"
    context: str = Field(default="", max_length=8000)
    max_clips: int = Field(default=7, ge=1, le=12)
    min_seconds: int = Field(default=30, ge=30, le=60)
    max_seconds: int = Field(default=60, ge=30, le=60)
    layout: Literal["blur", "crop", "smart"] = "smart"
    watch_folder: bool = True
    context_banner: bool = False
    banner_seconds: int = Field(default=7, ge=0, le=60)
    auto_watch_channels: bool = True
    channel_poll_minutes: int = Field(default=10, ge=1, le=1440)
    auto_upload: bool = False
    upload_privacy: Literal["public", "unlisted", "private"] = "public"
    upload_title_suffix: str = Field(default=" #shorts", max_length=40)
    upload_tags: str = Field(default="shorts, нарезка, лучшее", max_length=400)
    youtube_cookies_browser: str = Field(default="", max_length=32)

    @model_validator(mode="after")
    def validate_options(self):
        if self.min_seconds > self.max_seconds:
            raise ValueError("Минимальная длительность больше максимальной")
        if not self.base_url.startswith(("http://", "https://")):
            raise ValueError("Адрес модели должен начинаться с http:// или https://")
        if not self.model.strip():
            raise ValueError("Укажите название модели")
        if self.language != "auto" and self.language not in ("ru", "en", "de", "es", "fr", "uk", "kk"):
            raise ValueError("Неподдерживаемый код языка")
        return self


_lock = threading.RLock()


def get_settings() -> Settings:
    with _lock:
        path = DATA / "settings.json"
        return Settings.model_validate_json(path.read_text("utf-8")) if path.exists() else Settings()


def save_settings(settings: Settings):
    with _lock:
        tmp = DATA / "settings.tmp"
        tmp.write_text(settings.model_dump_json(indent=2), "utf-8")
        tmp.replace(DATA / "settings.json")


def public_settings(settings: Settings):
    result = settings.model_dump(exclude={"api_key"})
    result["supported_layouts"] = ["smart", "blur", "crop"]
    result["has_api_key"] = bool(settings.api_key or os.getenv("LLM_API_KEY"))
    return result


def write_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), "utf-8")
    tmp.replace(path)
