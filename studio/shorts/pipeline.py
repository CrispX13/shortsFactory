from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path

from .analysis import analyze
from .config import DATA, INCOMING, RESULTS, Settings, get_settings, write_json
from .media import Cancelled, extract_audio, probe, render, stamp, transcribe
from .store import Store
from . import youtube_source, youtube_upload

EXTENSIONS = {".mp4", ".mov", ".mkv", ".webm", ".m4v", ".avi", ".mts"}
logger = logging.getLogger(__name__)


def _parse_tags(raw: str) -> list[str]:
    return [t.strip().lstrip("#") for t in (raw or "").replace(";", ",").split(",") if t.strip()]


def _clip_description_for_youtube(clip: dict, source_name: str, source_url: str | None = None) -> str:
    parts = [(clip.get("description") or clip.get("title") or "").strip()]
    if source_url:
        parts.append(f"Фрагмент из видео «{source_name}»: {source_url}")
    elif source_name:
        parts.append(f"Фрагмент из видео «{source_name}»")
    return "\n\n".join(p for p in parts if p)


def upload_job_clip(store: Store, job_id: str, clip_index: int) -> dict:
    """Вручную загрузить конкретный готовый клип (1-based index) на подключённый YouTube-канал."""
    job = store.get(job_id)
    if not job or not job.get("result"):
        raise ValueError("Задание не найдено или клипы ещё не готовы")
    clips = job["result"].get("clips") or []
    if not (1 <= clip_index <= len(clips)):
        raise ValueError("Клип с таким номером не найден")
    clip = clips[clip_index - 1]
    if clip.get("youtube_url"):
        return {"url": clip["youtube_url"], "already_uploaded": True}
    settings = get_settings()
    video_path = RESULTS / job_id / clip["file"]
    source_url = job["result"].get("source_url")
    res = youtube_upload.upload_clip(
        video_path,
        title=clip.get("title") or "Фрагмент",
        description=_clip_description_for_youtube(clip, job["name"], source_url),
        tags=_parse_tags(settings.upload_tags),
        privacy=settings.upload_privacy,
        title_suffix=settings.upload_title_suffix,
    )
    clip["youtube_url"] = res["url"]
    clip["youtube_video_id"] = res["video_id"]
    clip["youtube_privacy"] = res["privacy"]
    clip.pop("upload_error", None)
    write_json(RESULTS / job_id / "manifest.json", job["result"])
    store.update(job_id, result=job["result"])
    return res


def poll_single_channel(
    store: Store,
    channel: dict,
    settings: Settings,
    *,
    is_initial: bool = False,
    fetcher=None,
) -> dict:
    """Опросить RSS одного YouTube-канала и поставить новые видео в очередь."""
    fetch_fn = fetcher or youtube_source.fetch_channel_feed_with_meta
    cid = channel["id"]
    try:
        ch_name, videos = fetch_fn(cid, limit=10, skip_shorts=True)
    except Exception as exc:
        logger.warning("Channel poll failed for %s: %s", cid, exc)
        store.update_channel_check(cid, last_error=str(exc)[:300])
        return {"channel_id": cid, "queued": 0, "error": str(exc)[:300]}

    latest = videos[0] if videos else None
    queued_jobs: list[str] = []
    job_options = settings.model_dump(exclude={"api_key"})

    if is_initial and videos:
        # По требованию пользователя: при добавлении канала сразу скачиваем и обрабатываем последнее видео,
        # а остальные старые ролики из RSS помечаем просмотренными, чтобы не качать весь архив.
        first = videos[0]
        if not store.is_video_seen(first["id"]):
            jid = store.enqueue_url(first["url"], job_options, name=first["title"], video_id=first["id"])
            store.mark_video_seen(
                first["id"], cid, title=first["title"], url=first["url"],
                published=first.get("published", ""), status="queued", job_id=jid,
            )
            queued_jobs.append(jid)
        for older in videos[1:]:
            if not store.is_video_seen(older["id"]):
                store.mark_video_seen(
                    older["id"], cid, title=older["title"], url=older["url"],
                    published=older.get("published", ""), status="skipped",
                )
    else:
        fresh = [v for v in videos if not store.is_video_seen(v["id"])][:3]
        for v in reversed(fresh):  # от более старого из пачки к свежему
            jid = store.enqueue_url(v["url"], job_options, name=v["title"], video_id=v["id"])
            store.mark_video_seen(
                v["id"], cid, title=v["title"], url=v["url"],
                published=v.get("published", ""), status="queued", job_id=jid,
            )
            queued_jobs.append(jid)

    store.update_channel_check(
        cid,
        name=ch_name or channel.get("name"),
        last_video_id=latest["id"] if latest else None,
        last_video_title=latest["title"] if latest else None,
        last_error=None,
    )
    return {"channel_id": cid, "queued": len(queued_jobs), "job_ids": queued_jobs, "error": None}


def poll_all_channels(store: Store, settings: Settings | None = None, *, fetcher=None) -> dict:
    cfg = settings or get_settings()
    channels = [c for c in store.list_channels() if c["enabled"]]
    total_queued = 0
    errors = 0
    results = []
    for ch in channels:
        res = poll_single_channel(store, ch, cfg, is_initial=False, fetcher=fetcher)
        total_queued += res.get("queued", 0)
        if res.get("error"):
            errors += 1
        results.append(res)
    return {"checked": len(channels), "queued": total_queued, "errors": errors, "details": results}


def process_job(store: Store, job: dict, shutdown=lambda: False):
    job_id = job["id"]
    work = DATA / "jobs" / job_id
    out = RESULTS / job_id
    work.mkdir(parents=True, exist_ok=True)
    out.mkdir(parents=True, exist_ok=True)
    settings = Settings(**job["options"])
    raw_source = str(job["source"])
    source_url: str | None = None

    def cancelled():
        return shutdown() or store.cancelled(job_id)

    def progress(value, message, stage=None):
        if cancelled():
            raise Cancelled()
        store.update(job_id, progress=round(value, 1), message=message,
                     stage=stage or ("transcribing" if value < 44 else "analyzing" if value < 68 else "rendering"))

    store.update(job_id, status="running", error=None)

    if raw_source.startswith(("http://", "https://")):
        source_url = raw_source
        progress(1, "Скачиваем видео с YouTube…", "downloading")

        def _on_dl(pct: float):
            progress(1 + min(pct, 100.0) * 0.06, f"Скачиваем с YouTube: {pct:.0f}%", "downloading")

        downloaded, info = youtube_source.download_video(
            source_url,
            DATA / "downloads",
            cookies_browser=settings.youtube_cookies_browser,
            cancel=cancelled,
            progress=_on_dl,
        )
        source = downloaded
        video_title = info.get("title") or job["name"]
        # Сохраняем локальный путь в БД, чтобы при перезапуске не качать видео повторно
        store.update(job_id, source=str(source.resolve()), name=video_title)
        job = {**job, "source": str(source.resolve()), "name": video_title}
    else:
        source = Path(raw_source)
        # Если ранее скачивалось из YouTube, пробуем восстановить URL из info.json
        info_json = source.with_suffix(".info.json")
        if info_json.exists():
            try:
                source_url = json.loads(info_json.read_text("utf-8")).get("webpage_url")
            except Exception:
                pass

    progress(7 if source_url else 1, "Проверяем исходный файл", "preparing")
    media = probe(source)
    if not media["has_audio"]:
        raise ValueError("В видео нет звуковой дорожки")
    if media["duration"] < settings.min_seconds:
        raise ValueError(f"Исходник короче {settings.min_seconds} секунд")
    transcript_path = out / "transcript.json"
    if transcript_path.exists():
        transcript = json.loads(transcript_path.read_text("utf-8"))
    else:
        audio = work / "audio.wav"
        if not audio.exists():
            progress(3, "Извлекаем звук", "preparing")
            extract_audio(source, audio, work / "audio.log", cancelled)
        transcript = transcribe(audio, settings, progress, cancelled)
        write_json(transcript_path, transcript)
        (out / "transcript.txt").write_text("\n".join(f"[{stamp(s['start'])} — {stamp(s['end'])}] {s['text']}" for s in transcript["segments"]), "utf-8")
    analysis_path = out / "highlights.json"
    progress(44, "Анализируем тематику и содержание", "analyzing")
    if analysis_path.exists():
        analysis = json.loads(analysis_path.read_text("utf-8"))
    else:
        analysis = analyze(transcript, settings, work / "analysis", progress, cancelled)
        write_json(analysis_path, analysis)
    words = [word for segment in transcript["segments"] for word in segment["words"]]
    manifest_path = out / "manifest.json"
    prev_clips_by_file: dict[str, dict] = {}
    if manifest_path.exists():
        try:
            prev_manifest = json.loads(manifest_path.read_text("utf-8"))
            for prev_c in prev_manifest.get("clips") or []:
                if prev_c.get("file"):
                    prev_clips_by_file[prev_c["file"]] = prev_c
        except Exception:
            pass

    clips = []
    for index, clip in enumerate(analysis["clips"], 1):
        progress(68 + 27 * (index - 1) / len(analysis["clips"]), f"Собираем ролик {index} из {len(analysis['clips'])}", "rendering")
        stem = f"clip_{index:02}"
        banner_text = (clip.get("banner") or clip.get("title") or "").strip() if settings.context_banner else None
        # Only validated, atomically renamed MP4s are reused on resume.
        if not (out / f"{stem}.mp4").exists():
            render(source, clip, words, out, stem, settings.layout, cancelled,
                   on_quality=lambda message: progress(68 + 27 * (index - .5) / len(analysis["clips"]),
                                                        f"Ролик {index}: {message.lower()}", "rendering"),
                   banner_text=banner_text, banner_seconds=settings.banner_seconds)
        quality_path = out / f"{stem}.quality.json"
        quality = json.loads(quality_path.read_text("utf-8")) if settings.layout == "smart" and quality_path.exists() else None
        summary = {key: quality[key] for key in ("status", "repaired", "checked_frames", "verification_seconds")} if quality else None
        entry = {**clip, "file": f"{stem}.mp4", "subtitles": f"{stem}.srt",
                 "duration": round(clip["end"] - clip["start"], 3), "framing_quality": summary}
        prev = prev_clips_by_file.get(entry["file"])
        if prev and prev.get("youtube_url"):
            entry["youtube_url"] = prev["youtube_url"]
            entry["youtube_video_id"] = prev.get("youtube_video_id")
            entry["youtube_privacy"] = prev.get("youtube_privacy")
        clips.append(entry)

    warnings = list(analysis.get("warnings") or [])
    result = {"source": job["name"], "source_url": source_url, "source_duration": media["duration"],
              "topic": analysis["topic"], "summary": analysis["summary"], "clips": clips, "warnings": warnings,
              "layout": settings.layout, "context_banner": settings.context_banner,
              "banner_seconds": settings.banner_seconds,
              "asr_model": settings.asr_model, "editor_model": settings.model}
    write_json(manifest_path, result)

    # Автоматическая публикация на подключённый YouTube-канал
    live_settings = get_settings()
    uploaded_count = 0
    if live_settings.auto_upload or settings.auto_upload:
        yt_status = youtube_upload.get_status()
        if not yt_status["connected"]:
            warnings.append("Автозагрузка на YouTube включена, но канал не подключён. Подключите его в разделе «Автопилот YouTube».")
        else:
            tags = _parse_tags(live_settings.upload_tags)
            privacy = live_settings.upload_privacy
            suffix = live_settings.upload_title_suffix
            for idx, entry in enumerate(clips, 1):
                if cancelled():
                    raise Cancelled()
                if entry.get("youtube_url"):
                    uploaded_count += 1
                    continue
                progress(95 + 4 * (idx - 1) / max(1, len(clips)),
                         f"Загружаем на YouTube: ролик {idx} из {len(clips)}", "uploading")
                try:
                    up = youtube_upload.upload_clip(
                        out / entry["file"],
                        title=entry.get("title") or "Фрагмент",
                        description=_clip_description_for_youtube(entry, job["name"], source_url),
                        tags=tags,
                        privacy=privacy,
                        title_suffix=suffix,
                        cancel=cancelled,
                    )
                    entry["youtube_url"] = up["url"]
                    entry["youtube_video_id"] = up["video_id"]
                    entry["youtube_privacy"] = up["privacy"]
                    entry.pop("upload_error", None)
                    uploaded_count += 1
                except Cancelled:
                    raise
                except Exception as exc:
                    logger.warning("YouTube upload failed for %s/%s: %s", job_id, entry["file"], exc)
                    entry["upload_error"] = str(exc)[:400]
                    warnings.append(f"Не удалось загрузить ролик {idx} на YouTube: {str(exc)[:180]}")
                write_json(manifest_path, result)
                store.update(job_id, result=result)

    write_json(manifest_path, result)
    if cancelled():
        raise Cancelled()
    done_msg = f"Готово: {len(clips)} роликов"
    if uploaded_count:
        done_msg += f" · загружено на YouTube: {uploaded_count}"
    store.update(job_id, status="done", stage="done", progress=100, message=done_msg, result=result)
    # Intermediate PCM is reproducible and can be very large for long recordings.
    (work / "audio.wav").unlink(missing_ok=True)


class Runner:
    def __init__(self, store):
        self.store = store
        self.stop = threading.Event()
        self.poll_now = threading.Event()
        self.seen = {}
        self.worker = threading.Thread(target=self.loop, daemon=True, name="pipeline")
        self.watcher = threading.Thread(target=self.watch, daemon=True, name="inbox")
        self.channel_watcher = threading.Thread(target=self.watch_channels, daemon=True, name="channels")

    def start(self):
        self.store.recover()
        self.worker.start()
        self.watcher.start()
        self.channel_watcher.start()

    def close(self):
        self.stop.set()
        self.poll_now.set()
        self.worker.join(timeout=5)
        self.watcher.join(timeout=2)
        self.channel_watcher.join(timeout=2)

    def trigger_channel_poll(self):
        self.poll_now.set()

    def watch_channels(self):
        last_run = 0.0
        while not self.stop.is_set():
            try:
                settings = get_settings()
                interval = max(1, int(settings.channel_poll_minutes)) * 60
                due = (time.monotonic() - last_run >= interval) or self.poll_now.is_set()
                if due:
                    forced = self.poll_now.is_set()
                    self.poll_now.clear()
                    if settings.auto_watch_channels or forced:
                        channels = [c for c in self.store.list_channels() if c["enabled"]]
                        if channels:
                            poll_all_channels(self.store, settings)
                    last_run = time.monotonic()
            except Exception:
                logger.exception("Channel watcher failed")
            # Ждём до 5 секунд или мгновенного триггера
            self.poll_now.wait(timeout=5)
            if self.stop.is_set():
                return

    def loop(self):
        while not self.stop.is_set():
            job = self.store.next_job()
            if job is None:
                self.stop.wait(1)
                continue
            try:
                process_job(self.store, job, self.stop.is_set)
            except Cancelled:
                if self.stop.is_set() and not self.store.cancelled(job["id"]):
                    self.store.update(job["id"], status="queued", message="Продолжим при следующем запуске")
                else:
                    self.store.update(job["id"], status="cancelled", message="Обработка остановлена")
            except Exception as error:
                logger.exception("Job %s failed", job["id"])
                # Exception messages never include provider response bodies or API keys.
                self.store.update(job["id"], status="error", message="Нужна проверка", error=str(error)[:3500])

    def watch(self):
        while not self.stop.wait(3):
            try:
                settings = get_settings()
                if not settings.watch_folder:
                    continue
                present = set()
                for source in INCOMING.iterdir():
                    if not source.is_file() or source.suffix.lower() not in EXTENSIONS:
                        continue
                    present.add(source)
                    stat = source.stat()
                    signature = (stat.st_size, stat.st_mtime_ns)
                    previous = self.seen.get(source)
                    if previous is None or previous[0] != signature:
                        self.seen[source] = (signature, time.monotonic())
                        continue
                    if time.monotonic() - previous[1] < 15 or time.time() - stat.st_mtime < 15:
                        continue
                    if stat.st_size:
                        self.store.enqueue(source, settings.model_dump(exclude={"api_key"}))
                self.seen = {p: value for p, value in self.seen.items() if p in present}
            except Exception:
                logger.exception("Inbox check failed")
