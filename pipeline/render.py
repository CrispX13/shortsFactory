"""Рендер вертикального клипа: нарезка, кадрирование 9:16, вжигание субтитров."""
from __future__ import annotations

import logging
import json
from pathlib import Path

from .config import Config
from .reframe import crop_expressions, plan_crop
from .subtitles import build_ass, words_for_clip
from .utils import PipelineError, Tools, ffprobe_info, has_audio, media_duration, run

LOG = logging.getLogger("shorts")


def _encoder_args(cfg: Config, tools: Tools) -> list[str]:
    choice = (cfg.render.encoder or "auto").lower()
    if choice == "auto":
        choice = "nvenc" if tools.has_nvenc() else "x264"
    if choice in ("nvenc", "h264_nvenc", "gpu") and tools.has_nvenc():
        return ["-c:v", "h264_nvenc", "-preset", "p5", "-tune", "hq",
                "-rc", "vbr", "-cq", str(cfg.render.crf), "-b:v", "0",
                "-maxrate", "14M", "-bufsize", "28M"]
    return ["-c:v", "libx264", "-preset", cfg.render.preset, "-crf", str(cfg.render.crf)]


def _filter_graph(cfg: Config, ass_name: str | None, plan: dict | None = None) -> str:
    w, h = cfg.render.width, cfg.render.height
    if (cfg.render.reframe or "blur").lower() == "crop":
        chain = (f"[0:v]scale={w}:{h}:force_original_aspect_ratio=increase:flags=lanczos,"
                 f"crop={w}:{h},setsar=1[v0]")
    else:
        # фон размываем в маленьком разрешении и растягиваем обратно: в 16 раз дешевле
        bw, bh = max(2, w // 4), max(2, h // 4)
        radius = max(0, min(round(cfg.render.blur / 4), min(bw, bh) // 4))
        smart = plan is not None
        chain = (
            ("[0:v]setpts=PTS-STARTPTS,split=3[b0][f0][track];" if smart else "[0:v]split=2[b0][f0];") +
            f"[b0]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"crop={bw}:{bh},boxblur={radius}:2,eq=brightness=-0.06,"
            f"scale={w}:{h}:flags=bilinear[b1];"
            f"[f0]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos[f1];"
            f"[b1][f1]overlay=(W-w)/2:(H-h)/2:format=auto[{'wide' if smart else 'v0'}]"
        )
        if smart:
            cx, cy, enabled = crop_expressions(plan, cfg.vision.smoothing_seconds)
            ratio = w / h
            chain += (
                f";[track]scale=trunc(iw*sar/2)*2:ih,setsar=1,"
                f"crop=w='trunc(min(iw,ih*{ratio:.8f})/2)*2':"
                f"h='trunc(min(ih,iw/{ratio:.8f})/2)*2':"
                f"x='max(0,min(iw-ow,iw*({cx})-ow/2))':"
                f"y='max(0,min(ih-oh,ih*({cy})-oh/2))',"
                f"scale={w}:{h}:flags=lanczos,setsar=1[focused];"
                f"[wide][focused]overlay=0:0:enable='{enabled}':format=auto[v0]"
            )
    if ass_name:
        chain += f";[v0]ass={ass_name}[v1]"
    return chain


def render_clip(cfg: Config, tools: Tools, source: Path, start: float, end: float,
                out: Path, *, transcript: dict | None = None, ass_name: str = "subs.ass",
                banner_text: str | None = None) -> Path:
    """Нарезать [start, end] и отрендерить вертикальный mp4 с субтитрами и верхней надписью."""
    out = Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    source = Path(source).resolve()  # ffmpeg запускается из каталога клипа
    dur = max(0.5, end - start)

    info = ffprobe_info(tools.ffprobe, source)
    src_dur = media_duration(info)
    if src_dur and start >= src_dur:
        raise PipelineError(f"старт {start:.1f}с за пределами видео ({src_dur:.1f}с)")
    end = min(end, src_dur - 0.05) if src_dur else end
    dur = max(0.5, end - start)

    ass_path = None
    want_subs = bool(transcript and cfg.subtitles.enabled and (cfg.subtitles.style or "karaoke") != "none")
    words = words_for_clip(transcript, start, end) if want_subs else []
    active_banner = (banner_text or "").strip() if cfg.banner.enabled else ""
    if cfg.banner.enabled and not active_banner and transcript:
        from .select import _auto_title
        clip_words = words_for_clip(transcript, start, end)
        if clip_words:
            active_banner = _auto_title(" ".join(w["word"] for w in clip_words))
    if words or active_banner:
        ass_path = build_ass(words, cfg, out.parent / ass_name, clip_start=start,
                             clip_duration=dur, banner_text=active_banner or None)
        if words:
            LOG.info("субтитры: %d слов", len(words))
        if active_banner:
            LOG.info("верхняя надпись (%.1f с): %s",
                     min(dur, cfg.banner.duration) if cfg.banner.duration > 0 else dur,
                     active_banner)

    plan = None
    if cfg.render.reframe == "smart":
        stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), {})
        sw, sh = float(stream.get("width") or 0), float(stream.get("height") or 0)
        if not sw or not sh:
            raise PipelineError("Не удалось определить размер исходного видео")
        try:
            num, den = (stream.get("sample_aspect_ratio") or "1:1").split(":")
            sw *= float(num)/float(den) if float(num) > 0 and float(den) > 0 else 1
        except (ValueError, ZeroDivisionError):
            pass
        rotation = float(stream.get("tags", {}).get("rotate", 0))
        for side in stream.get("side_data_list", []):
            rotation = float(side.get("rotation", rotation))
        if round(rotation) % 180:
            sw, sh = sh, sw
        plan = plan_crop(cfg, tools, source, start, end, transcript=transcript, aspect=sw/sh)
        out.with_suffix(".reframe.json").write_text(json.dumps(plan, ensure_ascii=False, indent=2), encoding="utf-8")
    elif cfg.render.reframe not in ("crop", "blur"):
        raise PipelineError(f"Неизвестный render.reframe: {cfg.render.reframe}")
    graph = _filter_graph(cfg, ass_name if ass_path else None, plan)
    graph_path = out.with_suffix(".filter.txt")
    graph_path.write_text(graph, encoding="utf-8")
    has_v1 = bool(ass_path)
    last = "[v1]" if has_v1 else "[v0]"

    cmd = [
        tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-stats",
        "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source),
    ]
    cmd += ["-filter_complex_script", str(graph_path), "-map", last]
    if has_audio(info):
        cmd += ["-map", "0:a:0"]
        if cfg.render.loudnorm:
            cmd += ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11"]
        cmd += ["-c:a", "aac", "-b:a", cfg.render.audio_bitrate, "-ar", "48000", "-ac", "2"]
    cmd += _encoder_args(cfg, tools)
    cmd += ["-pix_fmt", "yuv420p", "-r", str(cfg.render.fps),
            "-movflags", "+faststart", "-shortest", str(out)]

    LOG.info("рендер: %s  (%s–%s, %.1f с)", out.name, _t(start), _t(end), dur)
    try:
        run(cmd, cwd=out.parent)
    except PipelineError as e:
        # NVENC на некоторых драйверах падает — повторяем на x264
        if "nvenc" in " ".join(cmd) and "libx264" not in " ".join(cmd):
            LOG.warning("NVENC не смог (%s) — повтор на libx264", str(e)[:200])
            cfg.render.encoder = "x264"
            cmd = cmd[: cmd.index("-c:v")] + _encoder_args(cfg, tools) + cmd[cmd.index("-pix_fmt"):]
            run(cmd, cwd=out.parent)
        else:
            raise

    if not out.exists() or out.stat().st_size < 10_000:
        raise PipelineError(f"рендер не дал файла: {out}")
    LOG.info("готово: %s (%.1f МБ)", out.name, out.stat().st_size / 1e6)
    return out


def _t(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m}:{s:02d}"
