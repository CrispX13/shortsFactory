"""Общий каталог конвейера и редактора, работающий в одном сервере."""
from __future__ import annotations

import json
import threading
from copy import deepcopy
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool

from editor.config import Config
from editor.state import State
from editor.studio import ASSETS, Studio
from editor.utils import PipelineError, Tools

from .config import RESULTS, get_settings
from . import youtube_upload

REPOSITORY = Path(__file__).resolve().parents[2]
router = APIRouter()


class SharedEditor:
    def __init__(self, cfg: Config | None = None):
        cfg = cfg or Config.load(REPOSITORY / "config.studio.yaml")
        cfg.ensure_dirs()
        self.state = State(cfg.data / "state.db")
        self.studio = Studio(cfg, Tools.discover(cfg.tools_dir), self.state, media_roots=(RESULTS,))
        self.sync_lock = threading.Lock()
        self.synced = {}

    def import_legacy(self, store):
        settings = get_settings().model_dump(exclude={"api_key"})
        for video in self.state.list_videos():
            if video["id"].startswith("job_") or video["status"] != "done":
                continue
            clips = []
            for clip in self.state.clips_for(video["id"]):
                if not clip["file"] or not Path(clip["file"]).is_file():
                    continue
                clips.append({"file": Path(clip["file"]).name, "title": clip["title"] or "Фрагмент",
                              "description": clip["description"] or "", "reason": "",
                              "start": clip["start_s"], "end": clip["end_s"],
                              "duration": clip["end_s"] - clip["start_s"], "editor_clip": clip["id"]})
            if clips and video["file"]:
                result = {"editor_video": video["id"], "source": video["title"],
                          "source_duration": video["duration"], "topic": video["title"] or video["id"],
                          "summary": "Сохранённые клипы из редактора", "clips": clips, "warnings": []}
                store.import_completed(video, result, settings)

    def sync(self, store):
        """Перенести завершённые результаты в каталог один раз, сохраняя пользовательские правки."""
        with self.sync_lock:
            for job in store.list():
                if job["status"] != "done" or not job.get("result"):
                    continue
                if job["result"].get("editor_video"):
                    continue
                signature = (str(store.path.resolve()), job["updated"])
                if self.synced.get(job["id"]) == signature:
                    continue
                video_id = "job_" + job["id"]
                result = job["result"]
                source = Path(job["source"])
                if not source.is_file():
                    continue
                self.state.add_video(video_id, file=str(source), title=job["name"],
                                     duration=result["source_duration"], url=result.get("source_url"))
                work = self.studio.cfg.work / video_id
                cache = work / "transcript.json"
                if not cache.exists():
                    native = RESULTS / job["id"] / "transcript.json"
                    if not native.is_file():
                        continue
                    transcript = json.loads(native.read_text("utf-8"))
                    for segment in transcript["segments"]:
                        for word in segment.get("words", []):
                            word["word"] = word.get("word", word.get("text", ""))
                    work.mkdir(parents=True, exist_ok=True)
                    temp = cache.with_suffix(".tmp")
                    temp.write_text(json.dumps(transcript, ensure_ascii=False), "utf-8")
                    temp.replace(cache)
                existing = {c["id"] for c in self.state.clips_for(video_id)}
                for index, entry in enumerate(result["clips"], 1):
                    clip_id = f"{video_id}_c{index:02}"
                    if clip_id not in existing:
                        self.state.add_clip({**entry, "id": clip_id, "video_id": video_id,
                                             "file": str(RESULTS / job["id"] / entry["file"])})
                        self.state.save_clip_edit(
                            clip_id, title=entry["title"], start=entry["start"], end=entry["end"],
                            file=str(RESULTS / job["id"] / entry["file"]),
                            settings={"reframe": result.get("layout", "smart"), "reason": entry.get("reason"),
                                      "banner": entry.get("banner", "") if result.get("context_banner") else "",
                                      "banner_seconds": result.get("banner_seconds", 7)})
                    if entry.get("youtube_url"):
                        self.state.mark_uploaded(clip_id, entry["youtube_url"])
                self.state.set_status(video_id, "done")
                self.synced[job["id"]] = signature

    def public_job(self, job):
        result = deepcopy(job.get("result"))
        if not result:
            return job
        video_id = result.get("editor_video") or "job_" + job["id"]
        if not self.state.get_video(video_id):
            return job
        clips = self.state.reviewed_clips(video_id)
        originals = {entry.get("editor_clip") or f"{video_id}_c{index:02}": (index, entry)
                     for index, entry in enumerate(result["clips"], 1)}
        visible = []
        for clip in clips:
            if not clip["file"] or not Path(clip["file"]).is_file():
                continue
            clip_id = clip["id"]
            index, entry = originals.get(clip_id, (None, {
                "file": Path(clip["file"]).name, "description": clip["description"] or "", "reason": "",
            }))
            entry.update(title=clip["title"], start=clip["start_s"], end=clip["end_s"],
                         editor_video=video_id, editor_clip=clip_id, upload_index=index)
            entry["editor_url"] = f"/edit/?video={video_id}&clip={clip_id}"
            settings = json.loads(clip["settings"] or "{}")
            original = (RESULTS / job["id"] / entry["file"]).resolve()
            if Path(clip["file"] or "").resolve() != original:
                entry["framing_quality"] = None
                entry["banner"] = settings.get("banner", "")
                entry["subtitles"] = None
            cuts = settings.get("cuts", [])
            entry["cuts"] = cuts
            entry["framing_edits"] = settings.get("framing_edits", [])
            entry["duration"] = round(clip["end_s"] - clip["start_s"] - sum(c["end"] - c["start"] for c in cuts), 3)
            entry["media_url"] = f"/edit/media/{video_id}/{clip_id}"
            if clip["remote_url"]:
                entry["youtube_url"] = clip["remote_url"]
            visible.append(entry)
        result["clips"] = visible
        return {**job, "result": result}

    def upload(self, video_id: str, clip_id: str):
        with self.studio.lock:
            if self.studio.job and self.studio.job["running"]:
                raise PipelineError("Дождитесь завершения монтажа")
            clip = self.studio._clip(video_id, clip_id)
            if clip["remote_url"]:
                return {"url": clip["remote_url"], "already_uploaded": True}
            file = self.studio.media(video_id, clip_id)
            settings = get_settings()
            result = youtube_upload.upload_clip(
                file, title=clip["title"], description=clip["description"] or "",
                tags=[tag.strip() for tag in settings.upload_tags.split(",") if tag.strip()],
                privacy=settings.upload_privacy, title_suffix=settings.upload_title_suffix)
            self.state.mark_uploaded(clip_id, result["url"])
            return result


shared = SharedEditor()


@router.get("/edit/")
def index():
    return FileResponse(ASSETS / "index.html")


@router.get("/edit/{asset}")
def asset(asset: str):
    if asset not in ("studio.js", "studio.css"):
        raise HTTPException(404)
    return FileResponse(ASSETS / asset, media_type="text/javascript" if asset.endswith(".js") else "text/css")


@router.get("/edit/api/library")
def library(request: Request):
    shared.sync(request.app.state.job_store())
    return shared.studio.library()


@router.get("/edit/api/projects/{video_id}")
def project(video_id: str, request: Request):
    shared.sync(request.app.state.job_store())
    try:
        return shared.studio.project(video_id)
    except PipelineError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.get("/edit/media/{video_id}")
@router.get("/edit/media/{video_id}/{clip_id}")
def media(video_id: str, clip_id: str | None = None, download: bool = False):
    try:
        path = shared.studio.media(video_id, clip_id)
        return FileResponse(path, filename=path.name if download else None)
    except PipelineError as exc:
        raise HTTPException(404, str(exc)) from exc


@router.post("/edit/api/{action}")
async def action(action: str, payload: dict):
    try:
        if action == "render":
            return {"job": shared.studio.edit(payload)}
        if action == "new-clip":
            return {"clip": shared.studio.new_clip(str(payload["video"]), float(payload["position"]))}
        if action == "retry":
            return {"job": shared.studio.retry(str(payload["video"]))}
        if action == "decision":
            shared.studio.decide(str(payload["video"]), str(payload["clip"]), str(payload["decision"]))
        elif action in ("delete-clip", "restore-clip"):
            shared.studio.delete_clip(str(payload["video"]), str(payload["clip"]), restore=action == "restore-clip")
        elif action == "upload":
            return await run_in_threadpool(shared.upload, str(payload["video"]), str(payload["clip"]))
        else:
            raise HTTPException(404)
        return {"saved": True}
    except (ValueError, KeyError, TypeError):
        raise HTTPException(400, "Проверьте параметры запроса") from None
    except PipelineError as exc:
        raise HTTPException(409, str(exc)) from exc
    except Exception as exc:
        raise HTTPException(502, str(exc)[:400]) from exc
