from __future__ import annotations

import asyncio
from functools import lru_cache
import importlib.util
import json
import re
import shutil
import subprocess
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .config import DATA, INCOMING, RESULTS, ROOT, Settings, get_settings, public_settings, save_settings
from .media import ffmpeg
from .pipeline import EXTENSIONS, Runner, poll_all_channels, poll_single_channel, upload_job_clip
from .store import Store
from . import youtube_source, youtube_upload
from .editor_api import router as editor_router, shared

store = Store()
runner = Runner(store)


@asynccontextmanager
async def lifespan(app):
    shared.import_legacy(store)
    runner.start()
    yield
    runner.close()


app = FastAPI(title="Shorts Factory", lifespan=lifespan)
app.state.job_store = lambda: store
app.include_router(editor_router)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1", "localhost"])


@app.middleware("http")
async def local_browser_only(request: Request, call_next):
    origin = request.headers.get("origin")
    if request.method not in ("GET", "HEAD", "OPTIONS") and origin and origin != str(request.base_url).rstrip("/"):
        from fastapi.responses import JSONResponse
        return JSONResponse({"detail": "Запрос разрешён только с локальной страницы приложения"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
    return response


@app.get("/")
def index():
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/settings")
def settings_get():
    return public_settings(get_settings())


@app.put("/api/settings")
def settings_put(payload: dict):
    current = get_settings().model_dump()
    # Blank password preserves a previously saved credential.
    payload.pop("has_api_key", None)
    payload.pop("supported_layouts", None)
    if not payload.get("api_key"):
        payload.pop("api_key", None)
    try:
        settings = Settings(**{**current, **payload})
    except ValidationError as error:
        raise HTTPException(422, str(error)) from error
    save_settings(settings)
    return public_settings(settings)


def public_job(job):
    job = shared.public_job(job) if job.get("result") and job["status"] == "done" else job
    return {key: value for key, value in job.items() if key not in ("source", "fingerprint", "cancel")}


@app.get("/api/jobs")
def jobs_list():
    shared.sync(store)
    return [public_job(job) for job in store.list()]


def require_job(job_id):
    job = store.get(job_id)
    if job is None:
        raise HTTPException(404, "Задание не найдено")
    return job


@app.get("/api/jobs/{job_id}")
def job_get(job_id: str):
    shared.sync(store)
    return public_job(require_job(job_id))


@app.post("/api/jobs")
async def job_upload(file: UploadFile = File(...), options: str = Form("{}")):
    name = (file.filename or "video.mp4").replace("\\", "/").split("/")[-1]
    extension = Path(name).suffix.lower()
    if extension not in EXTENSIONS:
        raise HTTPException(400, "Поддерживаются MP4, MOV, MKV, WebM, M4V, AVI, MTS")
    try:
        overrides = json.loads(options)
        if not isinstance(overrides, dict):
            raise ValueError("Ожидался объект настроек")
        allowed = {"context", "max_clips", "layout", "language", "min_seconds", "max_seconds", "context_banner", "banner_seconds", "auto_upload"}
        settings = Settings(**{**get_settings().model_dump(), **{key: value for key, value in overrides.items() if key in allowed}})
    except (ValueError, TypeError) as error:
        raise HTTPException(422, str(error)) from error
    target = INCOMING / f"{uuid.uuid4().hex}{extension}"
    temporary = target.with_suffix(extension + ".upload")
    try:
        def copy_upload():
            with temporary.open("wb") as dest:
                shutil.copyfileobj(file.file, dest, length=8 * 1024 * 1024)
        await run_in_threadpool(copy_upload)
        if temporary.stat().st_size == 0:
            raise HTTPException(400, "Файл пуст")
        temporary.replace(target)
        job_id = store.enqueue(target, settings.model_dump(exclude={"api_key"}), name=name)
        return {"id": job_id}
    finally:
        temporary.unlink(missing_ok=True)
        await file.close()


@app.post("/api/jobs/url")
def job_from_url(payload: dict):
    url = str(payload.get("url") or "").strip()
    if not url.startswith(("http://", "https://")) or ("youtube.com" not in url and "youtu.be" not in url):
        raise HTTPException(400, "Укажите ссылку на видео YouTube (https://www.youtube.com/watch?v=... или https://youtu.be/...)")
    overrides = payload.get("options") if isinstance(payload.get("options"), dict) else {}
    allowed = {"context", "max_clips", "layout", "language", "min_seconds", "max_seconds", "context_banner", "banner_seconds", "auto_upload"}
    try:
        settings = Settings(**{**get_settings().model_dump(), **{key: value for key, value in overrides.items() if key in allowed}})
    except (ValueError, TypeError) as error:
        raise HTTPException(422, str(error)) from error
    vid = youtube_source.extract_video_id(url)
    name = f"YouTube ({vid})" if vid else url
    job_id = store.enqueue_url(url, settings.model_dump(exclude={"api_key"}), name=name, video_id=vid)
    return {"id": job_id}


@app.post("/api/jobs/{job_id}/cancel")
def job_cancel(job_id: str):
    job = require_job(job_id)
    if job["status"] == "queued":
        store.update(job_id, status="cancelled", cancel=1, message="Обработка остановлена")
    elif job["status"] == "running":
        store.update(job_id, cancel=1, message="Останавливаем после текущей операции…")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/retry")
def job_retry(job_id: str):
    job = require_job(job_id)
    if job["status"] not in ("error", "cancelled"):
        raise HTTPException(409, "Продолжить можно только остановленное задание или задание с ошибкой")
    src = str(job["source"] or "")
    if not src.startswith(("http://", "https://")) and not Path(src).exists():
        raise HTTPException(400, "Исходный файл больше не существует")
    store.update(job_id, status="queued", cancel=0, error=None, message="Продолжаем с сохранённого этапа")
    return {"ok": True}


@app.post("/api/jobs/{job_id}/clips/{clip_index}/upload")
async def job_clip_upload(job_id: str, clip_index: int):
    job = require_job(job_id)
    try:
        shared.sync(store)
        result = job.get("result") or {}
        clips = result.get("clips", [])
        if not 1 <= clip_index <= len(clips):
            raise ValueError("Клип с таким номером не найден")
        video_id = result.get("editor_video") or "job_" + job_id
        clip_id = clips[clip_index - 1].get("editor_clip") or f"{video_id}_c{clip_index:02}"
        res = await run_in_threadpool(shared.upload, video_id, clip_id)
        return res
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    except Exception as error:
        raise HTTPException(502, str(error)[:400]) from error


# ------------------------------------------------------------------ YouTube-каналы
@app.get("/api/channels")
def channels_list():
    return store.list_channels()


@app.post("/api/channels")
async def channels_add(payload: dict):
    raw_list = payload.get("urls")
    if isinstance(raw_list, str):
        raw_list = [ln.strip() for ln in raw_list.splitlines() if ln.strip()]
    elif not isinstance(raw_list, list):
        single = str(payload.get("url") or "").strip()
        raw_list = [ln.strip() for ln in single.splitlines() if ln.strip()] if single else []
    if not raw_list:
        raise HTTPException(400, "Укажите хотя бы одну ссылку на YouTube-канал")

    process_latest = payload.get("process_latest", True) is not False
    settings = get_settings()
    added, errors = [], []
    total_queued = 0

    for raw in raw_list[:20]:
        try:
            info = await run_in_threadpool(youtube_source.resolve_channel, raw)
            ch, is_new = store.upsert_channel(info["channel_id"], info["url"], info["name"], enabled=True)
            poll_res = await run_in_threadpool(
                poll_single_channel, store, ch, settings, is_initial=bool(is_new and process_latest)
            )
            total_queued += poll_res.get("queued", 0)
            added.append(store.get_channel(ch["id"]))
        except Exception as exc:
            errors.append({"input": raw, "error": str(exc)[:250]})

    if not added and errors:
        raise HTTPException(400, errors[0]["error"])
    return {"added": added, "queued": total_queued, "errors": errors, "channels": store.list_channels()}


@app.patch("/api/channels/{channel_id}")
def channel_toggle(channel_id: str, payload: dict):
    if store.get_channel(channel_id) is None:
        raise HTTPException(404, "Канал не найден")
    enabled = bool(payload.get("enabled", True))
    return store.set_channel_enabled(channel_id, enabled)


@app.delete("/api/channels/{channel_id}")
def channel_delete(channel_id: str):
    if not store.delete_channel(channel_id):
        raise HTTPException(404, "Канал не найден")
    return {"ok": True}


@app.post("/api/channels/poll")
async def channels_poll_now(payload: dict | None = None):
    payload = payload or {}
    cid = payload.get("channel_id")
    settings = get_settings()
    if cid:
        ch = store.get_channel(str(cid))
        if ch is None:
            raise HTTPException(404, "Канал не найден")
        res = await run_in_threadpool(poll_single_channel, store, ch, settings, is_initial=False)
        return {"checked": 1, "queued": res.get("queued", 0), "errors": 1 if res.get("error") else 0, "details": [res]}
    return await run_in_threadpool(poll_all_channels, store, settings)


# ------------------------------------------------------------------ Мой YouTube-канал (OAuth)
@app.get("/api/youtube/status")
def youtube_status():
    return youtube_upload.get_status()


@app.post("/api/youtube/client-secret")
async def youtube_upload_secret(file: UploadFile = File(...)):
    try:
        raw = await file.read()
        if len(raw) > 512 * 1024:
            raise HTTPException(400, "Файл слишком большой для client_secret.json")
        res = youtube_upload.save_client_secret(raw)
        return {**res, **youtube_upload.get_status()}
    except ValueError as error:
        raise HTTPException(400, str(error)) from error
    finally:
        await file.close()


@app.post("/api/youtube/connect")
def youtube_connect():
    try:
        return youtube_upload.start_oauth()
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.post("/api/youtube/complete")
async def youtube_complete(payload: dict):
    try:
        return await run_in_threadpool(youtube_upload.complete_oauth_manually, str(payload.get("code") or payload.get("url") or ""))
    except ValueError as error:
        raise HTTPException(400, str(error)) from error


@app.post("/api/youtube/disconnect")
def youtube_disconnect():
    youtube_upload.disconnect()
    return youtube_upload.get_status()


@app.get("/api/jobs/{job_id}/files/{name}")
def job_file(job_id: str, name: str, download: bool = False):
    job = require_job(job_id)
    if name == "manifest.json" and job.get("result"):
        shared.sync(store)
        headers = {"Content-Disposition": 'attachment; filename="manifest.json"'} if download else None
        return JSONResponse(public_job(job)["result"], headers=headers)
    if name == "transcript.txt" and (job.get("result") or {}).get("editor_video"):
        video = job["result"]["editor_video"]
        _, words = shared.studio._words(video)
        from fastapi.responses import PlainTextResponse
        text = " ".join(word["word"] for word in words)
        headers = {"Content-Disposition": 'attachment; filename="transcript.txt"'} if download else None
        return PlainTextResponse(text, headers=headers)
    if name not in ("transcript.txt", "transcript.json", "highlights.json", "manifest.json") and not re.fullmatch(r"clip_\d{2}\.(mp4|srt|ass)", name):
        raise HTTPException(404, "Файл не найден")
    path = (RESULTS / job_id / name).resolve()
    if not path.is_relative_to(RESULTS.resolve()) or not path.is_file():
        raise HTTPException(404, "Файл ещё не создан")
    return FileResponse(path, filename=name if download else None,
                        media_type="video/mp4" if name.endswith(".mp4") else None)


@lru_cache(maxsize=1)
def _ffmpeg_caps() -> tuple[bool, bool]:
    binary = ffmpeg()
    details = subprocess.run([binary, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15)
    return details.returncode == 0, (" ass " in details.stdout or " ass " in details.stderr)


@app.get("/api/health")
async def health():
    settings = get_settings()
    ff_ok, subs_ok = await run_in_threadpool(_ffmpeg_caps)
    model_status = "Внешний API настроен" if settings.provider == "openai" else "Ollama недоступна"
    model_ready = False
    if settings.provider == "heuristic":
        model_ready = True
        model_status = "Быстрый локальный отбор готов"
    elif settings.provider == "ollama":
        try:
            async with httpx.AsyncClient(timeout=3, trust_env=False) as client:
                response = await client.get(settings.base_url.rstrip("/") + "/api/tags")
            names = [m["name"] for m in response.json().get("models", [])]
            model_ready = settings.model in names or settings.model + ":latest" in names
            model_status = f"{settings.model} готова" if model_ready else f"В Ollama нет модели {settings.model}"
        except (httpx.HTTPError, ValueError, KeyError):
            pass
    else:
        import os
        model_ready = bool(settings.api_key or os.getenv("LLM_API_KEY"))
        if not model_ready:
            model_status = "Укажите API-ключ"
    yt_status = youtube_upload.get_status()
    return {"ffmpeg": ff_ok, "subtitles": subs_ok,
            "asr": bool(importlib.util.find_spec("faster_whisper")),
            "yt_dlp": bool(importlib.util.find_spec("yt_dlp")),
            "youtube_connected": yt_status["connected"],
            "youtube_channel": yt_status["channel_title"],
            "channels_count": len(store.list_channels()),
            "model_ready": model_ready,
            "model_status": model_status, "incoming": str(INCOMING), "results": str(RESULTS),
            "asr_model": settings.asr_model, "framing_verification": True}


app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
