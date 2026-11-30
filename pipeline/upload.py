"""Автовыгрузка клипов на площадку. Сейчас: YouTube Data API v3 (Shorts)."""
from __future__ import annotations

import logging
from pathlib import Path

from .config import Config
from .utils import PipelineError

LOG = logging.getLogger("shorts")

SCOPES = ["https://www.googleapis.com/auth/youtube.upload"]


def _paths(cfg: Config) -> tuple[Path, Path]:
    secret = cfg.root / cfg.upload.client_secret
    token = cfg.root / cfg.upload.token_file
    return secret, token


def _creds(cfg: Config, *, interactive: bool = False):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from google_auth_oauthlib.flow import InstalledAppFlow

    secret, token = _paths(cfg)
    creds = None
    if token.exists():
        try:
            creds = Credentials.from_authorized_user_file(str(token), SCOPES)
        except Exception as e:
            LOG.warning("не читается token-файл (%s) — потребуется вход заново", e)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            token.parent.mkdir(parents=True, exist_ok=True)
            token.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except Exception as e:
            LOG.warning("не удалось обновить токен: %s", e)
            creds = None
    if not interactive:
        raise PipelineError(
            "нет авторизации YouTube. Запустите один раз: run.cmd youtube-login "
            "(нужен свой client_secret.json из Google Cloud Console)"
        )
    if not secret.exists():
        raise PipelineError(f"нет файла {secret}. Скачайте OAuth client (Desktop) в Google Cloud Console.")
    flow = InstalledAppFlow.from_client_secrets_file(str(secret), SCOPES)
    creds = flow.run_local_server(port=0, open_browser=True,
                                  authorization_prompt_message="Откройте ссылку для входа в YouTube: {url}")
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text(creds.to_json(), encoding="utf-8")
    LOG.info("авторизация YouTube сохранена: %s", token.name)
    return creds


def login(cfg: Config) -> None:
    _creds(cfg, interactive=True)


def _build(cfg: Config, *, interactive: bool = False):
    from googleapiclient.discovery import build

    return build("youtube", "v3", credentials=_creds(cfg, interactive=interactive), cache_discovery=False)


def _title(cfg: Config, clip: dict) -> str:
    base = (clip.get("title") or "Фрагмент").strip()
    title = base + (cfg.upload.title_suffix or "")
    return title[:100]


def _description(cfg: Config, clip: dict) -> str:
    hashtags = " ".join(f"#{t.lstrip('#')}" for t in (cfg.upload.tags or []))
    tpl = cfg.upload.description_template or "{description}"
    text = tpl.format(
        description=(clip.get("description") or clip.get("title") or "").strip(),
        source_title=(clip.get("source_title") or "").strip(),
        source_url=(clip.get("source_url") or "").strip(),
        hashtags=hashtags,
        hook=(clip.get("hook") or "").strip(),
    )
    return text.strip()[:4900]


def upload_clip(cfg: Config, clip: dict, video_file: Path) -> str:
    """Загрузить один клип. Возвращает ссылку на видео."""
    from googleapiclient.http import MediaFileUpload

    if not video_file.exists():
        raise PipelineError(f"нет файла клипа: {video_file}")
    yt = _build(cfg)
    tags = list(cfg.upload.tags or [])
    for extra in (clip.get("description") or "").split():
        if extra.startswith("#") and len(extra) > 2:
            tags.append(extra.lstrip("#"))

    body = {
        "snippet": {
            "title": _title(cfg, clip),
            "description": _description(cfg, clip),
            "tags": tags[:30],
            "categoryId": str(cfg.upload.category_id or "22"),
            "defaultLanguage": "ru",
        },
        "status": {
            "privacyStatus": cfg.upload.privacy or "private",
            "selfDeclaredMadeForKids": bool(cfg.upload.made_for_kids),
        },
    }
    media = MediaFileUpload(str(video_file), mimetype="video/mp4", resumable=True)
    LOG.info("выгрузка на YouTube: %s", body["snippet"]["title"])
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        status, response = request.next_chunk()
        if status:
            LOG.info("  %d%%", int(status.progress() * 100))
    vid = response.get("id")
    url = f"https://youtube.com/shorts/{vid}"
    LOG.info("опубликовано: %s (%s)", url, cfg.upload.privacy)
    return url


def quota_note(cfg: Config, count: int) -> str:
    """Грубая оценка квоты: ~1600 единиц на загрузку, лимит 10 000 в сутки."""
    return f"{count} загрузок ≈ {count * 1600} из 10 000 единиц суточной квоты YouTube API"
