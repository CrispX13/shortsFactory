"""Локальная студия: импорт, черновики, правка и экспорт MP4."""
from __future__ import annotations

import json
import logging
import math
import mimetypes
import re
import shutil
import threading
import webbrowser
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import uuid4

from . import fetch, orchestrator, render
from .config import Config
from .select import build_words
from .state import State
from .timeline import intervals, retained
from .utils import PipelineError, Tools, VIDEO_EXTS, slugify

LOG = logging.getLogger("shorts")
ASSETS = Path(__file__).with_name("studio_assets")
YOUTUBE_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtu.be"}


class Studio:
    def __init__(self, cfg: Config, tools: Tools, state: State, *, media_roots: tuple[Path, ...] = ()):
        self.cfg = cfg
        self.tools = tools
        self.state = state
        self.lock = threading.Lock()
        self.job = None
        self.media_roots = (cfg.outbox.resolve(), *(path.resolve() for path in media_roots))

    def _start(self, label, work):
        with self.lock:
            if self.job and self.job["running"]:
                raise PipelineError("Дождитесь завершения текущей задачи")
            job = {"id": uuid4().hex, "label": label, "running": True, "error": None, "video": None}
            self.job = job

            def execute():
                error = None
                video = None
                try:
                    video = work()
                except Exception as exc:
                    LOG.exception("студия: %s", label)
                    error = str(exc)[-700:]
                with self.lock:
                    job.update(running=False, error=error, video=video)

            threading.Thread(target=execute, daemon=True, name="shorts-studio-job").start()
            return dict(job)

    def library(self):
        with self.lock:
            job = dict(self.job) if self.job else None
        return {
            "videos": [
                {k: row[k] for k in ("id", "title", "duration", "status", "error", "clip_count")}
                for row in self.state.list_videos()
            ],
            "job": job,
        }

    def video(self, video_id: str) -> dict:
        row = self.state.get_video(video_id)
        if not row:
            raise PipelineError("Исходник не найден")
        return row

    def _source(self, video: dict) -> Path:
        saved = Path(video["file"] or "")
        possible = [saved]
        if saved.resolve().parent == self.cfg.inbox.resolve():
            possible.append(self.cfg.work / "processed" / saved.name)
        for path in possible:
            if path.is_file() and path.suffix.lower() in VIDEO_EXTS:
                return path
        raise PipelineError("Файл исходника не найден на диске")

    def _words(self, video_id: str) -> tuple[str | None, list[dict]]:
        cache = (self.cfg.work / video_id / "transcript.json").resolve()
        if not cache.is_relative_to(self.cfg.work.resolve()) or not cache.is_file():
            return None, []
        version = format(cache.stat().st_mtime_ns, "x")
        return version, build_words(json.loads(cache.read_text(encoding="utf-8")))

    def _clip(self, video_id: str, clip_id: str) -> dict:
        clip = next((c for c in self.state.reviewed_clips(video_id) if c["id"] == clip_id), None)
        if clip is None:
            raise PipelineError("Клип не найден")
        return clip

    def project(self, video_id: str) -> dict:
        row = self.video(video_id)
        version, words = self._words(video_id)
        clips = []
        for clip in self.state.reviewed_clips(video_id):
            settings = json.loads(clip["settings"] or "{}")
            if settings.get("version") != version:
                settings.pop("corrections", None)
            rendered = bool(clip["file"] and Path(clip["file"]).is_file())
            clip = {k: clip[k] for k in ("id", "title", "start_s", "end_s", "decision", "uploaded")}
            clip.update(settings=settings, rendered=rendered)
            clips.append(clip)
        try:
            self._source(row)
            source_available = True
        except PipelineError:
            source_available = False
        return {
            "id": video_id, "title": row["title"], "duration": row["duration"],
            "source": source_available, "clips": clips, "version": version, "words": words,
            "defaults": {"reframe": self.cfg.render.reframe, "captions": self.cfg.subtitles.style},
        }

    def _prepare(self, path: Path, url: str | None = None, title: str | None = None) -> str:
        def progress(current: float, total: float):
            if total > 0:
                with self.lock:
                    self.job["progress"] = min(99, round(100 * current / total))

        clips = orchestrator.process_video(self.cfg, self.tools, self.state, path,
                                           url=url, title=title, do_upload=False,
                                           draft_only=True, progress=progress)
        if not clips:
            row = self.state.get_video(path.stem) or {}
            raise PipelineError(row.get("error") or "Фрагменты не найдены")
        return path.stem

    def import_url(self, url: str):
        parsed = urlsplit(url)
        if parsed.scheme != "https" or parsed.netloc.lower() not in YOUTUBE_HOSTS:
            raise PipelineError("Вставьте HTTPS-ссылку на видео YouTube")
        route = parsed.path.strip("/").split("/")
        if route == ["watch"]:
            video_id = parse_qs(parsed.query).get("v", [""])[0]
        elif len(route) == 1 and parsed.netloc.lower() == "youtu.be":
            video_id = route[0]
        elif len(route) == 2 and route[0] in ("shorts", "live"):
            video_id = route[1]
        else:
            video_id = ""
        if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
            raise PipelineError("Нужна ссылка на отдельное видео")
        url = f"https://www.youtube.com/watch?v={video_id}"

        def work():
            path, info = fetch.download(url, self.cfg, self.tools)
            return self._prepare(path, url, info.get("title"))

        return self._start("Импорт с YouTube", work)

    def import_file(self, stream, length: int, filename: str):
        suffix = Path(filename).suffix.lower()
        if suffix not in VIDEO_EXTS or not 1 <= length <= 8 * 1024**3:
            raise PipelineError("Поддерживаются видеофайлы размером до 8 ГБ")
        folder = self.cfg.work / "studio-input"
        folder.mkdir(parents=True, exist_ok=True)
        title = Path(filename).stem
        target = folder / f"{slugify(title)}-{uuid4().hex[:10]}{suffix}"
        created = False
        try:
            with target.open("xb") as dst:
                created = True
                remaining = length
                while remaining:
                    piece = stream.read(min(1024 * 1024, remaining))
                    if not piece:
                        raise PipelineError("Загрузка файла прервалась")
                    dst.write(piece)
                    remaining -= len(piece)
            return self._start("Расшифровка видео", lambda: self._prepare(target, title=title))
        except Exception:
            if created:
                target.unlink(missing_ok=True)
            raise

    def retry(self, video_id: str):
        row = self.video(video_id)
        path = self._source(row)
        if row["status"] in ("done", "skipped"):
            raise PipelineError("У этого задания уже есть результат")
        return self._start("Повтор обработки", lambda: self._prepare(path, row["url"], row["title"]))

    def edit(self, data: dict):
        video_id, clip_id = str(data["video"]), str(data["clip"])
        row = self.video(video_id)
        clip = self._clip(video_id, clip_id)
        source = self._source(row)
        if clip["uploaded"]:
            raise PipelineError("Этот клип уже опубликован")
        start, end = round(float(data["start"]), 3), round(float(data["end"]), 3)
        if not all(map(math.isfinite, (start, end))) or not (
            0 <= start < end <= (row["duration"] or 0) + 0.0005 and 0.5 <= end - start <= 180
        ):
            raise PipelineError("Выберите от 0,5 до 180 секунд внутри исходника")
        title = str(data["title"]).strip()[:100]
        if not title:
            raise PipelineError("Укажите название клипа")
        framing, captions = data["reframe"], data["captions"]
        if framing not in ("smart", "blur", "crop") or captions not in ("karaoke", "plain", "none"):
            raise PipelineError("Неизвестный режим кадра или субтитров")
        cuts = intervals(data.get("cuts", []), start, end)
        framing_edits = intervals(data.get("framing_edits", []), start, end, framing=True)
        retained(start, end, cuts)
        version, words = self._words(video_id)
        if version != data.get("version"):
            raise PipelineError("Расшифровка обновилась. Откройте клип заново")
        corrections = data.get("corrections", {})
        if not isinstance(corrections, dict) or len(corrections) > 1600:
            raise PipelineError("Слишком много правок субтитров")
        for index, value in corrections.items():
            if (not index.isascii() or not index.isdecimal() or len(index) > 9
                    or not 0 <= int(index) < len(words) or not isinstance(value, str) or len(value) > 120):
                raise PipelineError("Не удалось прочитать правку субтитров")
            words[int(index)]["word"] = " ".join(value.split())
        transcript = {"segments": [{"words": [w for w in words if w["word"]]}]}
        cfg = deepcopy(self.cfg)
        cfg.render.reframe = framing
        cfg.subtitles.style = captions
        settings = json.loads(clip["settings"] or "{}")
        cfg.subtitles.banner = str(data.get("banner", settings.get("banner", "")))[:160]
        cfg.subtitles.banner_seconds = min(60, max(0, float(data.get("banner_seconds", settings.get("banner_seconds", 7)))))
        if not math.isfinite(cfg.subtitles.banner_seconds):
            raise PipelineError("Проверьте длительность верхней надписи")
        settings.update(version=version, reframe=framing, captions=captions, corrections=corrections)
        settings.update(banner=cfg.subtitles.banner, banner_seconds=cfg.subtitles.banner_seconds)
        settings.update(cuts=cuts, framing_edits=framing_edits, shots=[])

        def work():
            # Новая версия публикуется в базе после рендера. Плеер может ещё читать предыдущую.
            revision = self.cfg.outbox / "studio" / uuid4().hex
            target = revision / f"{slugify(title)}.mp4"
            try:
                render.render_clip(cfg, self.tools, source, start, end, target,
                                   transcript=transcript, ass_name="captions.ass", cuts=cuts,
                                   framing_edits=framing_edits, shot_list=settings["shots"])
                self.state.save_clip_edit(clip_id, title=title, start=start, end=end,
                                          file=str(target), settings=settings)
            except Exception:
                shutil.rmtree(revision, ignore_errors=True)
                raise
            return video_id

        return self._start("Рендер клипа", work)

    def delete_clip(self, video_id: str, clip_id: str, *, restore: bool = False):
        with self.lock:
            if self.job and self.job["running"]:
                raise PipelineError("Дождитесь завершения текущей задачи")
            if not self.state.set_clip_deleted(video_id, clip_id, not restore):
                raise PipelineError("Клип не найден")

    def decide(self, video_id: str, clip_id: str, decision: str):
        if decision not in ("draft", "approved", "rejected"):
            raise PipelineError("Неизвестное решение")
        with self.lock:
            if self.job and self.job["running"]:
                raise PipelineError("Дождитесь завершения текущей задачи")
            clip = self._clip(video_id, clip_id)
            if decision == "approved" and not (clip["file"] and Path(clip["file"]).is_file()):
                raise PipelineError("Сначала отрендерите клип")
            self.state.set_clip_decision(clip_id, decision)

    def new_clip(self, video_id: str, position: float) -> str:
        row = self.video(video_id)
        self._source(row)
        duration = row["duration"] or 0
        if duration < 0.5 or not math.isfinite(position):
            raise PipelineError("Не удалось определить длительность исходника")
        start = round(max(0, min(position, duration - 1)), 3)
        end = math.floor(min(duration, start + self.cfg.clip.target_seconds) * 1000) / 1000
        clip_id = f"{video_id}_manual_{uuid4().hex[:10]}"
        with self.lock:
            if self.job and self.job["running"]:
                raise PipelineError("Дождитесь завершения текущей задачи")
            self.state.add_clip({"id": clip_id, "video_id": video_id, "title": "Новый клип",
                                 "start": start, "end": end})
        return clip_id

    def media(self, video_id: str, clip_id: str | None, *, download: bool = False) -> Path:
        if not clip_id:
            return self._source(self.video(video_id))
        clip = self._clip(video_id, clip_id)
        if download and clip["decision"] != "approved":
            raise PipelineError("Сначала одобрите клип")
        path = Path(clip["file"] or "").resolve()
        if not any(path.is_relative_to(root) for root in self.media_roots) or not path.is_file():
            raise PipelineError("Рендер клипа не найден")
        return path


def _handler(studio: Studio):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            LOG.debug(fmt, *args)

        def _headers(self, status: int, kind: str, length: int, extra: dict | None = None):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; object-src 'none'")
            for name, value in (extra or {}).items():
                self.send_header(name, str(value))
            self.end_headers()

        def _json(self, data: dict, status: int = 200):
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self._headers(status, "application/json; charset=utf-8", len(raw))
            if self.command != "HEAD":
                self.wfile.write(raw)

        def _file(self, path: Path, kind: str, *, download: bool = False):
            with path.open("rb") as file:
                size = path.stat().st_size
                start, end = 0, size - 1
                requested = self.headers.get("Range")
                extra = {"Accept-Ranges": "bytes"}
                if requested:
                    match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", requested)
                    if match and any(match.groups()):
                        first, last = match.groups()
                        start = int(first) if first else max(0, size - int(last))
                        if first and last:
                            end = min(end, int(last))
                    if not match or not any(match.groups()) or start > end:
                        self._headers(416, kind, 0, {"Content-Range": f"bytes */{size}"})
                        return
                    extra["Content-Range"] = f"bytes {start}-{end}/{size}"
                if download:
                    extra["Content-Disposition"] = f'attachment; filename="{slugify(path.stem)}.mp4"'
                remaining = end - start + 1
                self._headers(206 if requested else 200, kind, remaining, extra)
                if self.command == "HEAD":
                    return
                file.seek(start)
                while remaining:
                    piece = file.read(min(1024 * 1024, remaining))
                    if not piece:
                        return
                    self.wfile.write(piece)
                    remaining -= len(piece)

        def _local(self) -> bool:
            port = self.server.server_port
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            host = self.headers.get("Host", "")
            origin = self.headers.get("Origin")
            return host in hosts and (not origin or origin == f"http://{host}")

        def do_GET(self):
            if not self._local():
                self._json({"error": "Доступно только локально"}, 403)
                return
            path = urlsplit(self.path)
            parts = path.path.strip("/").split("/")
            try:
                if path.path in ("/", "/studio.css", "/studio.js"):
                    name, mime = {
                        "/": ("index.html", "text/html"),
                        "/studio.css": ("studio.css", "text/css"),
                        "/studio.js": ("studio.js", "text/javascript"),
                    }[path.path]
                    self._file(ASSETS / name, mime + "; charset=utf-8")
                elif path.path == "/api/library":
                    self._json(studio.library())
                elif len(parts) == 3 and parts[:2] == ["api", "projects"]:
                    self._json(studio.project(unquote(parts[2])))
                elif parts[0] == "media" and len(parts) in (2, 3):
                    download = "download" in parse_qs(path.query)
                    media = studio.media(unquote(parts[1]), unquote(parts[2]) if len(parts) == 3 else None,
                                         download=download)
                    self._file(media, mimetypes.guess_type(media.name)[0] or "application/octet-stream",
                               download=download)
                else:
                    self._json({"error": "Страница не найдена"}, 404)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except PipelineError as exc:
                self._json({"error": str(exc)}, 404)
            except FileNotFoundError:
                self._json({"error": "Файл не найден"}, 404)

        do_HEAD = do_GET

        def do_POST(self):
            if not self._local():
                self._json({"error": "Доступно только локально"}, 403)
                return
            path = urlsplit(self.path)
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if path.path == "/api/import-file":
                    name = parse_qs(path.query).get("name", [""])[0]
                    self._json({"job": studio.import_file(self.rfile, size, name)}, 202)
                    return
                if not 1 <= size <= 350_000 or self.headers.get_content_type() != "application/json":
                    self._json({"error": "Ожидается запрос JSON"}, 400)
                    return
                data = json.loads(self.rfile.read(size))
                if not isinstance(data, dict):
                    raise ValueError
                if path.path == "/api/import":
                    self._json({"job": studio.import_url(str(data["url"]).strip())}, 202)
                elif path.path == "/api/retry":
                    self._json({"job": studio.retry(str(data["video"]))}, 202)
                elif path.path == "/api/render":
                    self._json({"job": studio.edit(data)}, 202)
                elif path.path == "/api/decision":
                    studio.decide(str(data["video"]), str(data["clip"]), str(data["decision"]))
                    self._json({"saved": True})
                elif path.path in ("/api/delete-clip", "/api/restore-clip"):
                    studio.delete_clip(str(data["video"]), str(data["clip"]), restore=path.path == "/api/restore-clip")
                    self._json({"saved": True})
                elif path.path == "/api/new-clip":
                    clip = studio.new_clip(str(data["video"]), float(data["position"]))
                    self._json({"clip": clip}, 201)
                else:
                    self._json({"error": "Страница не найдена"}, 404)
            except (ValueError, KeyError, TypeError):
                self._json({"error": "Проверьте параметры запроса"}, 400)
            except PipelineError as exc:
                self._json({"error": str(exc)}, 409)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass
            except OSError as exc:
                self._json({"error": f"Ошибка файла или каталога: {exc}"}, 500)

    return Handler


def serve(cfg: Config, tools: Tools, state: State, *, port: int = 8765, open_browser: bool = True):
    studio = Studio(cfg, tools, state)
    with ThreadingHTTPServer(("127.0.0.1", port), _handler(studio)) as server:
        url = f"http://127.0.0.1:{server.server_port}"
        LOG.info("Shorts Studio: %s", url)
        if open_browser:
            webbrowser.open(url)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            LOG.info("студия остановлена")
