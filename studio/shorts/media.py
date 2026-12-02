from __future__ import annotations

import os
import re
import subprocess
import time
from functools import lru_cache
from pathlib import Path

from .config import DATA


class Cancelled(Exception):
    pass


def ffmpeg() -> str:
    import imageio_ffmpeg
    return os.getenv("FFMPEG_EXE") or imageio_ffmpeg.get_ffmpeg_exe()


@lru_cache(maxsize=4)
def filter_file_option(binary: str) -> str:
    # FFmpeg 9 removed -filter_complex_script in favour of the general file
    # argument syntax. Keep custom older FFmpeg builds working too.
    help_text = subprocess.run([binary, "-hide_banner", "-h", "full"], capture_output=True,
                               text=True, timeout=15, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    return "-filter_complex_script" if "-filter_complex_script" in help_text.stdout else "-/filter_complex"


def run_ffmpeg(args, log: Path, cancel=lambda: False, cwd=None):
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as output:
        process = subprocess.Popen(
            [ffmpeg(), "-hide_banner", "-nostdin", "-y", *map(str, args)],
            stdout=output, stderr=output, cwd=cwd,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        try:
            while process.poll() is None:
                if cancel():
                    raise Cancelled("Обработка остановлена")
                time.sleep(0.25)
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if process.returncode:
            tail = log.read_text("utf-8", errors="replace")[-2400:]
            raise RuntimeError(f"FFmpeg не смог обработать видео. Подробности: {log.name}\n{tail}")


def probe(path: Path) -> dict:
    import av
    with av.open(str(path)) as media:
        videos = list(media.streams.video)
        if not videos:
            raise ValueError("В файле нет видеодорожки")
        video = videos[0]
        duration = (media.duration / av.time_base) if media.duration else (
            float(video.duration * video.time_base) if video.duration else 0)
        if duration <= 0:
            raise ValueError("Не удалось определить длительность видео")
        return {"duration": duration, "width": video.width, "height": video.height,
                "has_audio": bool(list(media.streams.audio))}


def extract_audio(source: Path, target: Path, log: Path, cancel):
    temp = target.with_name("audio.partial.wav")
    run_ffmpeg(["-i", source, "-map", "0:a:0", "-vn", "-ar", "16000", "-ac", "1", "-c:a", "pcm_s16le", temp], log, cancel)
    temp.replace(target)


def group_words(words, max_seconds=11, max_chars=135):
    """Short, sentence-aware units with real source timestamps and stable IDs."""
    groups, pending = [], []
    for word in words:
        if word["end"] <= word["start"] or not word["text"].strip():
            continue
        pending.append(word)
        text = "".join(x["text"] for x in pending).strip()
        duration = pending[-1]["end"] - pending[0]["start"]
        if duration >= max_seconds or len(text) >= max_chars or (duration >= 3 and re.search(r"[.!?…][\"»]*$", text)):
            groups.append({"id": len(groups), "start": pending[0]["start"], "end": pending[-1]["end"], "text": text, "words": pending})
            pending = []
    if pending:
        groups.append({"id": len(groups), "start": pending[0]["start"], "end": pending[-1]["end"],
                       "text": "".join(x["text"] for x in pending).strip(), "words": pending})
    return groups


def transcribe(audio: Path, settings, progress, cancel):
    if settings.device == "cuda":
        from .cuda import prepare_cuda
        prepare_cuda()
    from faster_whisper import WhisperModel
    import gc
    progress(9, "Распознавание речи. При первом запуске загружается модель Whisper…")
    previous_model = Path(__file__).resolve().parents[2] / "data" / "models" / f"faster-whisper-{settings.asr_model}"
    reference = str(previous_model) if (previous_model / "model.bin").is_file() else settings.asr_model
    model = WhisperModel(reference, device=settings.device,
                         compute_type="int8" if settings.device == "cpu" else "float16",
                         download_root=str(DATA / "models"), cpu_threads=4)
    words = []
    try:
        segments, info = model.transcribe(str(audio), language=None if settings.language == "auto" else settings.language,
                                          word_timestamps=True, vad_filter=True, beam_size=5)
        for segment in segments:
            if cancel():
                raise Cancelled()
            for word in segment.words or []:
                words.append({"start": round(word.start, 3), "end": round(word.end, 3), "text": word.word})
            progress(10 + 33 * min(segment.end / max(info.duration, 1), 1),
                     f"Распознано {int(segment.end // 60)} мин. из {int(info.duration // 60)} мин.")
        groups = group_words(words)
        if not groups:
            raise ValueError("Речь не обнаружена. Проверьте звуковую дорожку и язык распознавания.")
        return {"language": info.language, "duration": info.duration, "segments": groups}
    finally:
        del model
        gc.collect()


def stamp(seconds, ass=False):
    factor = 100 if ass else 1000
    ticks = max(0, round(seconds * factor))
    hours, ticks = divmod(ticks, factor * 3600)
    minutes, ticks = divmod(ticks, factor * 60)
    secs, fraction = divmod(ticks, factor)
    return f"{hours}:{minutes:02}:{secs:02}.{fraction:02}" if ass else f"{hours:02}:{minutes:02}:{secs:02},{fraction:03}"


def ass_escape(text):
    return text.replace("\\", "＼").replace("{", "(").replace("}", ")").replace("\n", " ").strip()


def caption_groups(words, clip_start, clip_end):
    groups, pending = [], []
    for word in words:
        if word["end"] <= clip_start or word["start"] >= clip_end:
            continue
        clean = {"text": word["text"].strip(), "start": max(0, word["start"] - clip_start),
                 "end": min(clip_end, word["end"]) - clip_start}
        if clean["end"] <= clean["start"]:
            continue
        if pending and (len(" ".join(x["text"] for x in pending)) + len(clean["text"]) > 35 or
                        len(pending) >= 6 or clean["end"] - pending[0]["start"] > 3.5 or
                        clean["start"] - pending[-1]["end"] > 0.6):
            groups.append(pending)
            pending = []
        pending.append(clean)
        if re.search(r"[.!?…]$", clean["text"]):
            groups.append(pending)
            pending = []
    if pending:
        groups.append(pending)
    return groups


def wrap_banner(text: str, max_chars: int = 20) -> str:
    cleaned = " ".join((text or "").split()).strip()
    if not cleaned:
        return ""
    lines, cur = [], []
    for raw_word in cleaned.split(" "):
        word = ass_escape(raw_word)
        if cur and sum(len(x) + 1 for x in cur) + len(word) > max_chars:
            lines.append(" ".join(cur))
            cur = []
        cur.append(word)
    if cur:
        lines.append(" ".join(cur))
    return r"\N".join(lines)


def write_captions(words, start, end, folder: Path, stem: str,
                   banner_text: str | None = None, banner_seconds: float = 7.0):
    groups = caption_groups(words, start, end)
    srt, events = [], []
    if banner_text:
        wrapped = wrap_banner(banner_text)
        if wrapped:
            clip_dur = max(0.5, float(end) - float(start))
            b_end = min(clip_dur, float(banner_seconds)) if (banner_seconds and float(banner_seconds) > 0) else clip_dur
            events.append(f"Dialogue: 1,{stamp(0, True)},{stamp(max(0.5, b_end), True)},Banner,,0,0,0,,{{\\fad(120,300)}}{wrapped}")
    for index, group in enumerate(groups, 1):
        text = " ".join(word["text"] for word in group)
        srt.append(f"{index}\n{stamp(group[0]['start'])} --> {stamp(group[-1]['end'])}\n{text}\n")
        # Each phrase stays visible; the currently spoken word is highlighted.
        boundaries = sorted({group[0]["start"], group[-1]["end"], *[w[k] for w in group for k in ("start", "end")]})
        for left, right in zip(boundaries, boundaries[1:]):
            if right - left < 0.01:
                continue
            middle = (left + right) / 2
            phrase = " ".join(("{\\c&H75E5FF&}" if w["start"] <= middle < w["end"] else "{\\c&HFFFFFF&}") + ass_escape(w["text"]) for w in group)
            events.append(f"Dialogue: 0,{stamp(left, True)},{stamp(right, True)},Default,,0,0,0,,{phrase}")
    header = """[Script Info]
ScriptType: v4.00+
PlayResX: 1080
PlayResY: 1920
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,58,&H00FFFFFF,&H0075E5FF,&H00101010,&H80000000,-1,0,0,0,100,100,0,0,1,3,1,2,90,90,300,1
Style: Banner,Arial Black,78,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,7,0,8,70,70,210,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    (folder / f"{stem}.srt").write_text("\n".join(srt), "utf-8-sig")
    (folder / f"{stem}.ass").write_text(header + "\n".join(events) + "\n", "utf-8-sig")


def render(source, clip, words, folder, stem, layout, cancel, on_quality=None,
           banner_text: str | None = None, banner_seconds: float = 7.0):
    write_captions(words, clip["start"], clip["end"], folder, stem,
                   banner_text=banner_text, banner_seconds=banner_seconds)
    plan = None
    if layout == "smart":
        from .config import write_json
        from .framing import framing_graph, plan_framing
        from .framing_quality import geometry_issues, inspect_render, repair_plan
        plan = plan_framing(source, clip["start"], clip["end"], cancel)
        preflight = geometry_issues(plan)
        if preflight:
            plan = repair_plan(plan, preflight)
        graph = framing_graph(plan)
    elif layout == "blur":
        graph = ("[0:v:0]split=2[bg][fg];"
                 "[bg]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=12:2,scale=1080:1920[back];"
                 "[fg]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2[front];"
                 "[back][front]overlay=(W-w)/2:(H-h)/2,setsar=1[vertical];")
    elif layout == "crop":
        graph = "[0:v:0]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,setsar=1[vertical];"
    else:
        raise ValueError("Неизвестный способ кадрирования")
    # Use an ASCII relative ASS filename and cwd; avoids Windows drive/filter escaping bugs.
    caption_graph = f"[vertical]ass={stem}.ass,fps=30,format=yuv420p[out]"
    # A tracked clip can have many anchors; use a script instead of exceeding
    # Windows' command-line length limit.
    graph_file = folder / f"{stem}.filter.txt"
    partial = folder / f"{stem}.partial.mp4"
    duration = clip["end"] - clip["start"]
    history = []
    for attempt in range(2 if plan is not None else 1):
        graph_file.write_text(graph + caption_graph, "utf-8")
        run_ffmpeg(["-ss", f"{clip['start']:.3f}", "-i", source, "-t", f"{duration:.3f}",
                    filter_file_option(ffmpeg()), str(graph_file.resolve()), "-map", "[out]", "-map", "0:a:0", "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
                    "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-threads", "4",
                    "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", partial],
                   folder / "render.log", cancel, cwd=folder)
        actual = probe(partial)
        if (actual["width"] != 1080 or actual["height"] != 1920 or not actual["has_audio"]
                or abs(actual["duration"] - duration) > 0.5):
            raise RuntimeError("Проверка готового файла не прошла: неверный размер, звук или длительность")
        if plan is None:
            break
        if on_quality:
            on_quality("Проверяем лица и кадрирование в готовом ролике")
        inspection = inspect_render(partial, plan, cancel)
        history.append(inspection)
        if inspection["status"] == "passed" or not inspection["issues"] or attempt == 1:
            break
        repaired_plan = repair_plan(plan, inspection["issues"])
        if repaired_plan["sections"] == plan["sections"]:
            break  # Already using a full shot: don't encode identical output.
        if on_quality:
            on_quality("Исправляем проблемные участки кадра")
        plan = repaired_plan
        graph = framing_graph(plan)
    if plan is not None:
        write_json(folder / f"{stem}.framing.json", plan)
        quality = {"version": 1, **history[-1], "render_attempts": len(history),
                   "repaired": bool(preflight) or len(history) > 1,
                   "verification_seconds": round(sum(check["seconds"] for check in history), 3),
                   "history": history, "preflight_issues": preflight,
                   "scope": "sampled_face_visibility_and_crop_geometry"}
        write_json(folder / f"{stem}.quality.json", quality)
    if cancel():
        raise Cancelled()
    partial.replace(folder / f"{stem}.mp4")
    return actual
