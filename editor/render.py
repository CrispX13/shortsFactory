"""Рендер вертикального клипа: нарезка, кадрирование 9:16, вжигание субтитров."""
from __future__ import annotations

import logging
import tempfile
from copy import deepcopy
from pathlib import Path

from .config import Config
from .reframe import Shot, analyze
from .subtitles import build_ass, words_for_clip
from .timeline import override_shots, retained
from .utils import PipelineError, Tools, ffprobe_info, has_audio, media_duration, run
from pipeline.utils import filter_file_option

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


def _during(shot: Shot) -> str:
    start = max(0, shot.start - 0.00005)
    end = max(0, shot.end - 0.00005)
    return f"gte(t,{start:.6f})*lt(t,{end:.6f})"


def _coordinate(shots: list[Shot], face: int, axis: int) -> str:
    return "0.5" + "".join(
        f"+({shot.centers[face][axis] - 0.5:.5f})*{_during(shot)}" for shot in shots
    )


def _crop(w: int, h: int, shots: list[Shot], face: int = 0, *, panel: bool = False) -> str:
    x = f"iw*({_coordinate(shots, face, 0)})-ow/2"
    target_y = "0.27" if panel else "0.33"
    y = f"ih*({_coordinate(shots, face, 1)})-oh*{target_y}" if shots else "(ih-oh)/2"
    sw, sh = (w * 13 // 20 * 2, h * 13 // 20 * 2) if panel else (w, h)
    return (f"scale={sw}:{sh}:force_original_aspect_ratio=increase:flags=lanczos,"
            f"crop={w}:{h}:x='{x}':y='{y}',setsar=1")


def _blur(cfg: Config, video: str, output: str) -> str:
    w, h = cfg.render.width, cfg.render.height
    bw, bh = max(4, w // 4 // 2 * 2), max(4, h // 4 // 2 * 2)
    radius = min(max(0, round(cfg.render.blur / 4)), min(bw, bh) // 4)
    return (f"{video}split=2[b0][f0];"
            f"[b0]scale={bw}:{bh}:force_original_aspect_ratio=increase:flags=bilinear,"
            f"crop={bw}:{bh},boxblur={radius}:2,eq=brightness=-0.08,"
            f"scale={w}:{h}:flags=bilinear,setsar=1[b1];"
            f"[f0]scale={w}:{h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1[f1];"
            f"[b1][f1]overlay=(W-w)/2:(H-h)/2:format=auto{output}")


def _filter_graph(cfg: Config, ass_name: str | None, shots: list[Shot], *, manual: bool = False) -> str:
    w, h = cfg.render.width, cfg.render.height
    mode = "smart" if manual else (cfg.render.reframe or "blur").lower()
    if mode == "crop":
        chain = f"[0:V:0]{_crop(w, h, [])}[v0]"
    elif mode == "smart" and any(s.centers for s in shots):
        branches = {layout: [s for s in shots if s.mode == layout]
                    for layout in ("blur", "crop", "stack")}
        active = [layout for layout, spans in branches.items() if spans]
        inputs = {layout: f"[in_{layout}]" if len(active) > 1 else "[clock]" for layout in active}
        outputs = {layout: f"[out_{layout}]" if len(active) > 1 else "[v0]" for layout in active}
        graph = [f"[0:V:0]fps={cfg.render.fps}:start_time=0:round=near[clock]"]
        if len(active) > 1:
            graph.append(f"[clock]split={len(active)}" + "".join(inputs.values()))
        if branches["blur"]:
            graph.append(_blur(cfg, inputs["blur"], outputs["blur"]))
        if branches["crop"]:
            graph.append(f"{inputs['crop']}{_crop(w, h, branches['crop'])}{outputs['crop']}")
        if branches["stack"]:
            top = h // 4 * 2
            panels = branches["stack"]
            graph.extend([f"{inputs['stack']}split=2[left][right]",
                          f"[left]{_crop(w, top, panels, panel=True)}[top]",
                          f"[right]{_crop(w, h - top, panels, 1, panel=True)}[bottom]",
                          f"[top][bottom]vstack=inputs=2{outputs['stack']}"])
        if len(active) > 1:
            base = outputs[active[0]]
            for index, layout in enumerate(active[1:], 1):
                dst = "[v0]" if index == len(active) - 1 else f"[mix_{index}]"
                enable = "+".join(_during(s) for s in branches[layout])
                graph.append(f"{base}{outputs[layout]}overlay=enable='{enable}':format=auto{dst}")
                base = dst
        chain = ";".join(graph)
    else:
        chain = _blur(cfg, "[0:V:0]", "[v0]")
    if ass_name:
        chain += f";[v0]ass={ass_name}[v1]"
    return chain


def _splice(video: str, kept: list[tuple[float, float]], *, audio: bool, loudnorm: bool) -> str:
    count = len(kept)
    graph = []
    if count > 1:
        graph.append(f"{video}split={count}" + "".join(f"[segment_v{i}]" for i in range(count)))
        if audio:
            graph.append(f"[0:a:0]asplit={count}" + "".join(f"[segment_a{i}]" for i in range(count)))
    streams = []
    for i, (start, end) in enumerate(kept):
        bounds = f"start={start:.3f}:end={end:.3f}"
        v = f"[segment_v{i}]" if count > 1 else video
        graph.append(f"{v}trim={bounds},setpts=PTS-STARTPTS[part_v{i}]")
        streams.append(f"[part_v{i}]")
        if audio:
            a = f"[segment_a{i}]" if count > 1 else "[0:a:0]"
            graph.append(f"{a}atrim={bounds},asetpts=PTS-STARTPTS[part_a{i}]")
            streams.append(f"[part_a{i}]")
    graph.append("".join(streams) + f"concat=n={count}:v=1:a={int(audio)}[edited_v]"
                 + ("[joined_a]" if audio else ""))
    if audio:
        graph.append("[joined_a]" + ("loudnorm=I=-14:TP=-1.5:LRA=11" if loudnorm else "anull") + "[edited_a]")
    return ";".join(graph)


def render_clip(cfg: Config, tools: Tools, source: Path, start: float, end: float,
                out: Path, *, transcript: dict | None = None, ass_name: str = "subs.ass",
                cuts: list[dict] | None = None, framing_edits: list[dict] | None = None,
                shot_list: list[dict] | None = None) -> Path:
    """Нарезать [start, end] и отрендерить вертикальный mp4 с субтитрами."""
    out = Path(out).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    source = Path(source).resolve()  # ffmpeg запускается из каталога клипа
    info = ffprobe_info(tools.ffprobe, source)
    src_dur = media_duration(info)
    end = min(end, src_dur) if src_dur else end
    if not 0 <= start < end or end - start < 0.5:
        raise PipelineError("границы клипа должны давать хотя бы 0,5 с внутри исходника")
    dur = end - start
    kept = retained(start, end, cuts) if cuts else []
    audio = has_audio(info)

    shots = []
    if (cfg.render.reframe or "blur").lower() == "smart":
        stream = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"
                       and not s.get("disposition", {}).get("attached_pic")), {})
        width, height = stream.get("width", 0), stream.get("height", 0)
        rotation = next((s["rotation"] for s in stream.get("side_data_list", [])
                         if "rotation" in s), 0)
        if rotation % 180:
            width, height = height, width
        shots = analyze(tools.ffmpeg, source, start, dur, width, height,
                        cfg.render.width / cfg.render.height, fps=cfg.render.fps,
                        stack=cfg.render.stack_faces)
        LOG.info("кадрирование: %s", ", ".join(f"{s.start:.2f}–{s.end:.2f}: {s.mode}" for s in shots))
    if shot_list is not None:
        shot_list.extend({"start": round(start + s.start, 3), "end": round(start + s.end, 3),
                          "mode": s.mode} for s in shots)
    if framing_edits:
        fallback = ((0.5, 0.5),) if cfg.render.reframe == "crop" else ()
        shots = override_shots(shots, framing_edits, start, dur, fallback)
    ass_path = None
    if transcript and cfg.subtitles.enabled and (cfg.subtitles.style or "karaoke") != "none":
        words = words_for_clip(transcript, start, end)
        if words:
            stacked = [(shot.start, shot.end) for shot in shots if shot.mode == "stack"]
            subtitle_cfg = deepcopy(cfg)
            subtitle_cfg.subtitles.banner = ""
            ass_path = build_ass(words, subtitle_cfg, out.parent / ass_name, clip_start=start, stacked=stacked)
            LOG.info("субтитры: %d слов", len(words))
    graph = _filter_graph(cfg, ass_name if ass_path else None, shots, manual=bool(framing_edits))
    has_v1 = bool(ass_path)
    last = "[v1]" if has_v1 else "[v0]"
    if kept:
        graph += ";" + _splice(last, kept, audio=audio, loudnorm=cfg.render.loudnorm)
        last = "[edited_v]"
    if cfg.subtitles.banner.strip() and cfg.subtitles.banner_seconds > 0:
        banner_name = Path(ass_name).stem + "-banner.ass"
        build_ass([], cfg, out.parent / banner_name)
        graph += f";{last}ass={banner_name}[banner_v]"
        last = "[banner_v]"

    cmd = [
        tools.ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-stats",
        "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(source),
    ]
    script = None
    if len(graph) > 6000:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", suffix=".ffgraph",
                                         dir=out.parent, delete=False) as file:
            script = Path(file.name)
            file.write(graph)
    cmd += ([filter_file_option(tools.ffmpeg), str(script)] if script else ["-filter_complex", graph])
    cmd += ["-map", last]
    if audio:
        cmd += ["-map", "[edited_a]" if kept else "0:a:0"]
        if cfg.render.loudnorm and not kept:
            cmd += ["-af", "loudnorm=I=-14:TP=-1.5:LRA=11"]
        cmd += ["-c:a", "aac", "-b:a", cfg.render.audio_bitrate, "-ar", "48000", "-ac", "2"]
    cmd += _encoder_args(cfg, tools)
    cmd += ["-pix_fmt", "yuv420p", "-r", str(cfg.render.fps),
            "-movflags", "+faststart", "-shortest", str(out)]

    LOG.info("рендер: %s  (%s–%s, %.1f с)", out.name, _t(start), _t(end), dur)
    try:
        try:
            run(cmd, cwd=out.parent)
        except PipelineError as e:
            # NVENC на некоторых драйверах падает — повторяем на x264.
            if "h264_nvenc" not in cmd:
                raise
            LOG.warning("NVENC не смог (%s) — повтор на libx264", str(e)[:200])
            cfg.render.encoder = "x264"
            cmd = cmd[: cmd.index("-c:v")] + _encoder_args(cfg, tools) + cmd[cmd.index("-pix_fmt"):]
            run(cmd, cwd=out.parent)
    finally:
        if script:
            script.unlink(missing_ok=True)

    if not out.exists() or out.stat().st_size < 10_000:
        raise PipelineError(f"рендер не дал файла: {out}")
    LOG.info("готово: %s (%.1f МБ)", out.name, out.stat().st_size / 1e6)
    return out


def _t(sec: float) -> str:
    m, s = divmod(int(sec), 60)
    return f"{m}:{s:02d}"
