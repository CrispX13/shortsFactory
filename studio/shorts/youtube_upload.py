"""OAuth 2.0 авторизация и автозагрузка Shorts на YouTube (YouTube Data API v3)."""
from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .config import DATA
from .media import Cancelled

logger = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
]

CLIENT_SECRET_PATH = DATA / "youtube_client_secret.json"
TOKEN_PATH = DATA / "youtube_token.json"
CHANNEL_INFO_PATH = DATA / "youtube_channel.json"

_auth_lock = threading.Lock()
_auth_state: dict = {
    "in_progress": False,
    "auth_url": "",
    "redirect_uri": "",
    "error": "",
    "flow": None,
    "server": None,
}


def save_client_secret(raw_bytes: bytes) -> dict:
    """Проверить и сохранить client_secret.json из Google Cloud Console."""
    try:
        parsed = json.loads(raw_bytes.decode("utf-8-sig"))
    except Exception as exc:
        raise ValueError("Файл не является корректным JSON") from exc
    if not isinstance(parsed, dict) or not any(k in parsed for k in ("installed", "web")):
        raise ValueError("Это не Google OAuth client_secret.json (нет секции installed/web)")
    section = parsed.get("installed") or parsed.get("web") or {}
    if not section.get("client_id") or not section.get("client_secret"):
        raise ValueError("В client_secret.json отсутствуют client_id или client_secret")
    CLIENT_SECRET_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = CLIENT_SECRET_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(parsed, ensure_ascii=False, indent=2), "utf-8")
    tmp.replace(CLIENT_SECRET_PATH)
    return {"ok": True, "client_type": "installed" if "installed" in parsed else "web"}


def _load_credentials():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not TOKEN_PATH.exists():
        return None
    try:
        # Сохраняем фактически выданные права при переносе существующего подключения.
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH))
    except Exception as exc:
        logger.warning("Failed to read YouTube token: %s", exc)
        return None
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            TOKEN_PATH.write_text(creds.to_json(), "utf-8")
            return creds
        except Exception as exc:
            logger.warning("Failed to refresh YouTube token: %s", exc)
            return None
    return None


def _build_youtube_client(creds):
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp
    from googleapiclient.discovery import build

    authed_http = AuthorizedHttp(creds, http=httplib2.Http(timeout=30))
    return build("youtube", "v3", http=authed_http, cache_discovery=False)


def _fetch_my_channel(creds) -> dict:
    yt = _build_youtube_client(creds)
    resp = yt.channels().list(part="snippet", mine=True).execute()
    items = resp.get("items") or []
    if not items:
        return {"id": "", "title": "Мой YouTube-аккаунт", "url": "https://studio.youtube.com"}
    item = items[0]
    cid = item.get("id") or ""
    snippet = item.get("snippet") or {}
    title = snippet.get("title") or "Мой YouTube-канал"
    custom = snippet.get("customUrl") or ""
    url = f"https://www.youtube.com/{custom}" if custom else f"https://www.youtube.com/channel/{cid}"
    return {"id": cid, "title": title, "url": url}


def _finalize_with_code(flow, code: str) -> None:
    flow.fetch_token(code=code)
    creds = flow.credentials
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    TOKEN_PATH.write_text(creds.to_json(), "utf-8")
    try:
        ch = _fetch_my_channel(creds)
    except Exception as exc:
        logger.warning("Connected YouTube, but channel lookup failed: %s", exc)
        ch = {"id": "", "title": "YouTube-канал подключён", "url": "https://studio.youtube.com"}
    CHANNEL_INFO_PATH.write_text(json.dumps(ch, ensure_ascii=False, indent=2), "utf-8")
    with _auth_lock:
        _auth_state["in_progress"] = False
        _auth_state["auth_url"] = ""
        _auth_state["error"] = ""
        _auth_state["flow"] = None


def get_status() -> dict:
    """Публичный статус подключения YouTube (без утечки ключей и токенов)."""
    channel: dict = {}
    if CHANNEL_INFO_PATH.exists():
        try:
            channel = json.loads(CHANNEL_INFO_PATH.read_text("utf-8"))
        except Exception:
            channel = {}
    connected = False
    if TOKEN_PATH.exists():
        try:
            tok = json.loads(TOKEN_PATH.read_text("utf-8"))
            connected = bool(tok.get("refresh_token") or tok.get("token"))
        except Exception:
            connected = False
    with _auth_lock:
        in_progress = bool(_auth_state["in_progress"])
        auth_url = _auth_state["auth_url"]
        auth_error = _auth_state["error"]
    return {
        "has_client_secret": CLIENT_SECRET_PATH.exists(),
        "connected": connected,
        "channel_id": channel.get("id", ""),
        "channel_title": channel.get("title", ""),
        "channel_url": channel.get("url", ""),
        "auth_in_progress": in_progress,
        "auth_url": auth_url,
        "auth_error": auth_error,
    }


def disconnect() -> None:
    TOKEN_PATH.unlink(missing_ok=True)
    CHANNEL_INFO_PATH.unlink(missing_ok=True)
    with _auth_lock:
        srv = _auth_state.get("server")
        if srv is not None:
            try:
                srv.server_close()
            except Exception:
                pass
        _auth_state["in_progress"] = False
        _auth_state["error"] = ""
        _auth_state["auth_url"] = ""
        _auth_state["flow"] = None
        _auth_state["server"] = None


def start_oauth() -> dict:
    """Синхронно создать ссылку входа Google OAuth (127.0.0.1) и ждать callback в фоне."""
    if not CLIENT_SECRET_PATH.exists():
        raise ValueError(
            "Сначала загрузите файл client_secret.json (OAuth Desktop Client из Google Cloud Console)."
        )
    from google_auth_oauthlib.flow import InstalledAppFlow

    with _auth_lock:
        old_srv = _auth_state.get("server")
        if old_srv is not None:
            try:
                old_srv.server_close()
            except Exception:
                pass
            _auth_state["server"] = None

    result_holder: dict = {}

    class _CallbackHandler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            return

        def do_GET(self):
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            if "error" in qs:
                err = qs["error"][0]
                result_holder["error"] = f"Google отклонил вход ({err}). Проверьте, что ваш Gmail добавлен в Test users в Google Cloud Console."
                html = (
                    "<html><head><meta charset='utf-8'><title>Ошибка входа</title></head>"
                    "<body style='background:#101213;color:#f2b89d;font-family:Segoe UI,sans-serif;padding:40px;text-align:center'>"
                    f"<h2>Вход не выполнен: {err}</h2>"
                    "<p>Убедитесь, что в Google Cloud Console → OAuth consent screen ваш email добавлен в раздел <b>Test users</b>.</p>"
                    "</body></html>"
                )
                body = html.encode("utf-8")
                self.send_response(400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            code = (qs.get("code") or [""])[0]
            if not code:
                self.send_response(204)
                self.end_headers()
                return

            result_holder["code"] = code
            html = (
                "<html><head><meta charset='utf-8'><title>Shorts Factory — Вход выполнен</title></head>"
                "<body style='background:#101213;color:#c7f581;font-family:Segoe UI,sans-serif;padding:50px;text-align:center'>"
                "<h2>✓ YouTube-канал подключается к Shorts Factory!</h2>"
                "<p style='color:#edf1ee'>Вернитесь на вкладку студии Shorts Factory — эту вкладку можно закрыть.</p>"
                "<script>setTimeout(()=>window.close(),1500);</script>"
                "</body></html>"
            )
            body = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    # Слушаем строго на 127.0.0.1 (IPv4), чтобы избежать зависаний IPv6 localhost и перехвата прокси
    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    server.timeout = 300
    port = server.server_port
    redirect_uri = f"http://127.0.0.1:{port}/"

    flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET_PATH), SCOPES)
    flow.redirect_uri = redirect_uri
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        prompt="consent",
        include_granted_scopes="true",
    )

    with _auth_lock:
        _auth_state["in_progress"] = True
        _auth_state["auth_url"] = auth_url
        _auth_state["redirect_uri"] = redirect_uri
        _auth_state["error"] = ""
        _auth_state["flow"] = flow
        _auth_state["server"] = server

    def _wait_callback():
        try:
            # Ждём до получения code или error (игнорируя возможные запросы favicon)
            deadline_Polls = 60
            server.timeout = 5
            for _ in range(deadline_Polls):
                with _auth_lock:
                    if not _auth_state["in_progress"] or _auth_state.get("server") is not server:
                        return
                server.handle_request()
                if "code" in result_holder or "error" in result_holder:
                    break

            if "error" in result_holder:
                with _auth_lock:
                    _auth_state["error"] = result_holder["error"]
                    _auth_state["in_progress"] = False
                return

            code = result_holder.get("code")
            if not code:
                with _auth_lock:
                    if _auth_state.get("server") is server and _auth_state["in_progress"]:
                        _auth_state["error"] = "Время ожидания входа истекло. Попробуйте ещё раз."
                        _auth_state["in_progress"] = False
                return

            _finalize_with_code(flow, code)
        except Exception as exc:
            logger.exception("YouTube OAuth callback/token exchange failed")
            with _auth_lock:
                _auth_state["error"] = f"Не удалось завершить вход в Google: {str(exc)[:350]}"
                _auth_state["in_progress"] = False
        finally:
            try:
                server.server_close()
            except Exception:
                pass
            with _auth_lock:
                if _auth_state.get("server") is server:
                    _auth_state["server"] = None

    threading.Thread(target=_wait_callback, daemon=True, name="youtube-oauth").start()
    return get_status()


def complete_oauth_manually(raw_url_or_code: str) -> dict:
    """Резервное завершение входа: если браузер/VPN не пустил на 127.0.0.1, можно вставить URL или code."""
    text = (raw_url_or_code or "").strip()
    if not text:
        raise ValueError("Вставьте адрес страницы после входа Google (http://127.0.0.1:.../?code=...) или сам код")
    code = text
    if "code=" in text:
        parsed = urlparse(text if "://" in text else "http://x/?" + text.lstrip("?"))
        qs = parse_qs(parsed.query)
        code = (qs.get("code") or [""])[0]
    if not code:
        raise ValueError("В указанной ссылке не найден параметр code=")

    with _auth_lock:
        flow = _auth_state.get("flow")
        srv = _auth_state.get("server")

    if flow is None:
        raise ValueError("Сначала нажмите кнопку «Войти в мой YouTube-канал», затем вставьте ссылку")

    try:
        _finalize_with_code(flow, code)
        if srv is not None:
            try:
                srv.server_close()
            except Exception:
                pass
        return get_status()
    except Exception as exc:
        logger.exception("Manual YouTube OAuth exchange failed")
        raise ValueError(f"Ошибка обмена кода на токен: {str(exc)[:300]}") from exc


def upload_clip(
    video_path: Path,
    *,
    title: str,
    description: str = "",
    tags: list[str] | None = None,
    privacy: str = "public",
    title_suffix: str = " #shorts",
    category_id: str = "22",
    made_for_kids: bool = False,
    on_progress=None,
    cancel=lambda: False,
) -> dict:
    """Загрузить один готовый MP4-клип на подключённый YouTube-канал."""
    from googleapiclient.http import MediaFileUpload

    if not video_path.exists():
        raise ValueError(f"Файл клипа не найден: {video_path.name}")
    creds = _load_credentials()
    if creds is None:
        raise RuntimeError(
            "YouTube-канал не подключён. Откройте раздел «Автопилот YouTube» и нажмите «Войти в YouTube»."
        )

    clean_title = (title or "Фрагмент").strip()
    suffix = (title_suffix or "").strip()
    if suffix and suffix.lower() not in clean_title.lower():
        clean_title = f"{clean_title} {suffix}"
    clean_title = clean_title[:100]

    tag_list = [t.strip().lstrip("#") for t in (tags or []) if t and t.strip()]
    for word in (description or "").split():
        if word.startswith("#") and len(word) > 2:
            cleaned = word.lstrip("#").strip(".,!?;:")
            if cleaned and cleaned not in tag_list:
                tag_list.append(cleaned)

    desc = (description or clean_title).strip()
    if "#shorts" not in desc.lower():
        desc = f"{desc}\n\n#shorts"
    desc = desc[:4900]

    body = {
        "snippet": {
            "title": clean_title,
            "description": desc,
            "tags": tag_list[:30],
            "categoryId": str(category_id or "22"),
            "defaultLanguage": "ru",
        },
        "status": {
            "privacyStatus": privacy if privacy in ("public", "unlisted", "private") else "public",
            "selfDeclaredMadeForKids": bool(made_for_kids),
        },
    }

    yt = _build_youtube_client(creds)
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", chunksize=4 * 1024 * 1024, resumable=True)
    logger.info("Uploading to YouTube (%s): %s", body["status"]["privacyStatus"], clean_title)
    request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    response = None
    while response is None:
        if cancel():
            raise Cancelled("Загрузка на YouTube остановлена")
        status, response = request.next_chunk()
        if status and on_progress:
            on_progress(int(status.progress() * 100))
    vid = (response or {}).get("id")
    if not vid:
        raise RuntimeError("YouTube API не вернул ID загруженного видео")
    url = f"https://youtube.com/shorts/{vid}"
    logger.info("Uploaded to YouTube: %s", url)
    return {"video_id": vid, "url": url, "privacy": body["status"]["privacyStatus"]}
