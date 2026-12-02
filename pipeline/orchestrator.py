"""Оркестратор: папка-инбокс, каналы, полный проход по видео -> клипы -> выгрузка."""
from __future__ import annotations

import json
import logging
import shutil
import time
from collections.abc import Callable
from pathlib import Path

from . import fetch, render, select, transcribe, upload
from .config import Config
from .state import State
from .utils import (PipelineError, Tools, VIDEO_EXTS, ffprobe_info, fmt_time,
                    media_duration, slugify)

LOG = logging.getLogger("shorts")


# ------------------------------------------------------------------ каналы
def channels_file(cfg: Config) -> Path:
    return cfg.root / "channels.txt"


def load_channels(cfg: Config) -> list[str]:
    out = list(cfg.source.channels or [])
    f = channels_file(cfg)
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and line not in out:
                out.append(line)
    return out


def add_channel(cfg: Config, url: str) -> str:
    f = channels_file(cfg)
    existing = load_channels(cfg)
    if url in existing:
        return "уже в списке"
    with f.open("a", encoding="utf-8") as fh:
        fh.write(url.strip() + "\n")
    return "добавлен"


# ------------------------------------------------------------------ инбокс
def _is_stable(path: Path, wait: float = 1.5) -> bool:
    try:
        s1 = path.stat().st_size
        time.sleep(wait)
        s2 = path.stat().st_size
        return s1 == s2 and s2 > 0
    except FileNotFoundError:
        return False


def scan_inbox(cfg: Config) -> list[Path]:
    found: list[Path] = []
    for p in sorted(cfg.inbox.iterdir()):
        if p.is_file() and p.suffix.lower() in VIDEO_EXTS:
            found.append(p)
    return found


# ------------------------------------------------------------------ одно видео
def _clip_meta(cfg: Config, clip: dict, video: Path) -> dict:
    return {
        "title": clip.get("title") or "Фрагмент",
        "description": clip.get("description") or "",
        "hook": clip.get("hook") or "",
        "tags": list(cfg.upload.tags or []),
        "start": clip["start"],
        "end": clip["end"],
        "score": clip.get("score"),
        "selection": clip.get("selection"),
        "reason": clip.get("reason"),
        "source": str(video),
    }


def process_video(cfg: Config, tools: Tools, state: State, video: Path, *,
                  url: str | None = None, title: str | None = None,
                  force: bool = False, do_upload: bool | None = None,
                  draft_only: bool = False,
                  progress: Callable[[float, float], None] | None = None) -> list[dict]:
    video = video.resolve()
    try:
        return _process_video(cfg, tools, state, video, url=url, title=title,
                              force=force, do_upload=do_upload, draft_only=draft_only,
                              progress=progress)
    except Exception as exc:
        state.add_video(video.stem, url=url, title=title, file=str(video))
        state.set_status(video.stem, "failed", str(exc)[-700:])
        raise


def _process_video(cfg: Config, tools: Tools, state: State, video: Path, *,
                   url: str | None, title: str | None, force: bool,
                   do_upload: bool | None, draft_only: bool,
                   progress: Callable[[float, float], None] | None) -> list[dict]:
    vid = video.stem
    prev = state.get_video(vid)
    if prev and prev.get("status") == "done" and not force:
        existing = state.clips_for(vid)
        if draft_only or any(c["file"] for c in existing):
            LOG.info("«%s» уже обработано — пропускаю", video.name)
            return existing

    info = ffprobe_info(tools.ffprobe, video)
    duration = media_duration(info)
    if duration < cfg.clip.min_seconds:
        state.add_video(vid, url=url, title=title, file=str(video), duration=duration)
        state.set_status(vid, "skipped", "видео короче минимальной длины клипа")
        LOG.warning("«%s» короче %.0f с — пропускаю", video.name, cfg.clip.min_seconds)
        return []

    state.add_video(vid, url=url, title=title or vid, file=str(video), duration=duration)
    state.set_status(vid, "processing")
    LOG.info("=" * 70)
    LOG.info("видео: %s  (%s)", video.name, fmt_time(duration))

    transcript_path = cfg.work / vid / "transcript.json"
    if not transcript_path.exists() and duration > 3 * 3600:
        LOG.warning("видео длиннее 3 часов — расшифровка займёт очень долго")

    state.set_status(vid, "transcribing")
    transcript = transcribe.transcribe(cfg, tools, video, force=force, progress=progress)
    state.set_status(vid, "selecting")
    clips = select.select_clips(cfg, transcript)
    if not clips:
        state.set_status(vid, "failed", "не удалось выбрать фрагменты (нет речи?)")
        return []

    if draft_only:
        for i, clip in enumerate(clips, start=1):
            meta = _clip_meta(cfg, clip, video)
            state.add_clip({**meta, "id": f"{vid}_c{i:02d}", "video_id": vid})
        state.set_status(vid, "done")
        return state.clips_for(vid)

    state.set_status(vid, "rendering")
    outdir = cfg.outbox / vid
    outdir.mkdir(parents=True, exist_ok=True)
    if force:  # старые версии клипов с другими именами не должны мешаться
        for old in outdir.iterdir():
            if old.is_file():
                old.unlink(missing_ok=True)
    meta_all = []
    saved: list[dict] = []
    for i, clip in enumerate(clips, start=1):
        meta = _clip_meta(cfg, clip, video)
        name = f"{i:02d}_{slugify(meta['title'])}"
        out_file = outdir / f"{name}.mp4"
        try:
            render.render_clip(cfg, tools, video, clip["start"], clip["end"], out_file,
                               transcript=transcript, ass_name=f"{name}.ass")
        except PipelineError as e:
            LOG.error("клип %d не отрендерился: %s", i, e)
            continue

        meta.update({"id": f"{vid}_c{i:02d}", "video_id": vid, "file": str(out_file),
                     "parts": [name]})
        (outdir / f"{name}.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                             encoding="utf-8")
        state.add_clip({**meta, "start": clip["start"], "end": clip["end"]})
        meta_all.append(meta)
        saved.append(meta)

    if not saved:
        state.set_status(vid, "failed", "ни один клип не отрендерился")
        LOG.error("клипы не получились — смотрите логи выше")
        return []

    _write_report(outdir, video, meta_all, duration)
    state.set_status(vid, "done")
    LOG.info("клипов готово: %d → %s", len(saved), outdir)

    if do_upload if do_upload is not None else cfg.upload.enabled:
        upload_pending(cfg, state, limit=len(saved))
    return state.clips_for(vid)


def _write_report(outdir: Path, video: Path, metas: list[dict], duration: float) -> None:
    lines = [f"# {video.name}", "", f"Длительность: {fmt_time(duration)}", "",
             "| # | Тайм-код | Длит. | Заголовок |", "|---|----------|-------|-----------|"]
    for i, m in enumerate(metas, start=1):
        dur = m["end"] - m["start"]
        lines.append(f"| {i} | {fmt_time(m['start'])}–{fmt_time(m['end'])} | {dur:.0f} с | {m['title']} |")
    (outdir / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# ------------------------------------------------------------------ выгрузка
def upload_pending(cfg: Config, state: State, *, limit: int = 10) -> int:
    if not cfg.upload.enabled:
        LOG.info("автовыгрузка выключена (upload.enabled: false)")
        return 0
    pending = [clip for clip in state.pending_clips(approved_only=cfg.upload.approved_only)
               if clip["file"] and Path(clip["file"]).is_file()][:limit]
    if not pending:
        return 0
    LOG.info("к выгрузке: %d, %s", len(pending), upload.quota_note(cfg, len(pending)))
    done = 0
    for clip in pending:
        f = Path(clip["file"] or "")
        if not f.is_file():
            continue
        try:
            url = upload.upload_clip(cfg, clip, f)
            state.mark_uploaded(clip["id"], url)
            done += 1
        except Exception as e:
            LOG.error("выгрузка %s не удалась: %s", f.name, e)
    return done


# ------------------------------------------------------------------ каналы
def poll_channels(cfg: Config, tools: Tools, state: State) -> int:
    channels = load_channels(cfg)
    if not channels:
        return 0
    known = state.known_video_ids()
    added = 0
    for channel in channels:
        try:
            cid = fetch.resolve_channel_id(channel)
            feed = fetch.channel_feed(cid, limit=max(cfg.source.videos_per_check, 1) + 4)
        except Exception as e:
            LOG.warning("канал %s: %s", channel, e)
            continue
        fresh = [v for v in feed if v["id"] not in known][: cfg.source.videos_per_check]
        if not fresh:
            LOG.info("канал %s: новых видео нет", channel)
            continue
        for v in reversed(fresh):  # сначала старые из пачки
            LOG.info("новое видео на канале: %s — %s", v["id"], v["title"])
            state.add_video(v["id"], url=v["url"], title=v["title"], channel=cid)
            added += 1
    return added


# ------------------------------------------------------------------ проход
def run_once(cfg: Config, tools: Tools, state: State, *, limit: int | None = None,
             force: bool = False) -> dict:
    summary = {"inbox": 0, "downloaded": 0, "processed": 0, "clips": 0, "uploaded": 0}

    if (cfg.source.mode or "both") in ("channels", "both"):
        summary["downloaded"] = poll_channels(cfg, tools, state)

    # скачиваем всё, что помечено new и пришло из каналов
    for row in state.videos_with_status("new"):
        if limit is not None and summary["processed"] >= limit:
            break
        url = row.get("url")
        path = Path(row["file"]) if row.get("file") else None
        if path is None and url:
            try:
                path, info = fetch.download(url, cfg, tools)
                state.add_video(row["id"], url=url, title=info.get("title") or row["id"],
                                channel=info.get("channel"), file=str(path))
            except Exception as e:
                state.set_status(row["id"], "failed", str(e)[:500])
                LOG.error("скачивание %s не удалось: %s", url, e)
                continue
        if path and path.exists():
            clips = process_video(cfg, tools, state, path, url=url,
                                  title=row.get("title"), force=force)
            summary["processed"] += 1
            summary["clips"] += len(clips)

    # локальные файлы из inbox
    for path in scan_inbox(cfg):
        if limit is not None and summary["processed"] >= limit:
            break
        if not _is_stable(path):
            LOG.warning("файл ещё копируется: %s", path.name)
            continue
        if state.get_video(path.stem) and not force:
            continue
        clips = process_video(cfg, tools, state, path, force=force)
        summary["inbox"] += 1
        summary["processed"] += 1
        summary["clips"] += len(clips)
        _archive_source(cfg, state, path)

    summary["uploaded"] = upload_pending(cfg, state)
    return summary


def _archive_source(cfg: Config, state: State, path: Path) -> None:
    """Убрать обработанный файл из inbox, чтобы не обрабатывать повторно."""
    row = state.get_video(path.stem)
    if not row or row["status"] not in ("done", "skipped"):
        return
    done_dir = cfg.work / "processed"
    done_dir.mkdir(parents=True, exist_ok=True)
    target = done_dir / path.name
    if target.exists():
        LOG.warning("файл с именем %s уже в архиве, исходник остался в inbox", path.name)
        return
    try:
        shutil.move(str(path), str(target))
        state.add_video(path.stem, file=str(target.resolve()))
    except Exception as e:
        LOG.warning("не удалось убрать %s из inbox: %s", path.name, e)


def watch(cfg: Config, tools: Tools, state: State) -> None:
    interval = max(1, int(cfg.source.poll_minutes)) * 60
    LOG.info("режим наблюдения: опрос инбокса каждые 20 с, каналов — каждые %d мин", interval)
    LOG.info("Ctrl+C — остановить")
    last_channels = 0.0
    while True:
        try:
            now = time.time()
            if (cfg.source.mode or "both") in ("channels", "both") and now - last_channels >= interval:
                poll_channels(cfg, tools, state)
                last_channels = now
            for row in state.videos_with_status("new"):
                url = row.get("url")
                path = Path(row["file"]) if row.get("file") else None
                if path is None and url:
                    try:
                        path, info = fetch.download(url, cfg, tools)
                    except Exception as e:
                        LOG.error("скачивание %s не удалось: %s", url, e)
                        continue
                    state.add_video(row["id"], url=url, title=info.get("title") or row["id"],
                                    file=str(path))
                if path and path.exists():
                    process_video(cfg, tools, state, path, url=url, title=row.get("title"))
            for path in scan_inbox(cfg):
                if not _is_stable(path):
                    continue
                if state.get_video(path.stem):
                    continue
                process_video(cfg, tools, state, path)
                _archive_source(cfg, state, path)
            upload_pending(cfg, state)
        except KeyboardInterrupt:
            LOG.info("остановлено пользователем")
            return
        except Exception as e:
            LOG.exception("ошибка в цикле: %s", e)
        time.sleep(20)
