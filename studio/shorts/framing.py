"""Local face-guided framing. Only the selected clip is sampled, once per second.

YuNet finds face boxes, not identities or the active speaker. Nearby faces stay
together; separated groups get a stable left/top and right/bottom composition.
"""
from __future__ import annotations

import math
import tempfile
from pathlib import Path
from statistics import median

MODEL = Path(__file__).parent / "assets" / "face_detection_yunet_2023mar.onnx"


def bounds(faces):
    return (min(f["x"] for f in faces), min(f["y"] for f in faces),
            max(f["x"] + f["w"] for f in faces), max(f["y"] + f["h"] for f in faces))


def _prominent(groups):
    # Compare background portraits with the main person in their own panel.
    # A smaller host in a separate camera window must still be preserved.
    return [[f for f in group if f["w"]*f["h"] >= max(g["w"]*g["h"] for g in group)*.32] for group in groups]


def subject_groups(faces, width, height):
    """Drop small background faces, and keep adjacent participants together."""
    valid = [f for f in faces if f["score"] >= .70 and f["w"] > 0 and f["h"] > 0]
    if not valid:
        return []
    largest = max(f["w"] * f["h"] for f in valid)
    valid = sorted((f for f in valid if f["w"] * f["h"] >= max(.0012, largest * .20)),
                   key=lambda f: f["w"] * f["h"], reverse=True)[:6]
    if not valid:
        return []
    valid.sort(key=lambda f: f["x"] + f["w"] / 2)
    x0, _, x1, _ = bounds(valid)
    # If all heads fit safely in a portrait, there is no need to split the shot.
    if len(valid) == 1 or (x1 - x0) * width * 1.25 <= height * 9 / 16:
        return _prominent([valid])
    gap, split = max((valid[i + 1]["x"] - valid[i]["x"] - valid[i]["w"], i + 1)
                     for i in range(len(valid) - 1))
    if gap < .025:
        return _prominent([valid])
    return _prominent([valid[:split], valid[split:]])


def detect_faces(frame, detector):
    import cv2
    h, w = frame.shape[:2]
    scale = min(1., 960 / w)
    small = cv2.resize(frame, (round(w * scale), round(h * scale))) if scale < 1 else frame
    sh, sw = small.shape[:2]
    detector.setInputSize((sw, sh))
    _, detected = detector.detect(small)
    faces = []
    for row in (() if detected is None else detected):
        x, y, fw, fh = map(float, row[:4])
        left, top = max(0., x / sw), max(0., y / sh)
        right, bottom = min(1., (x + fw) / sw), min(1., (y + fh) / sh)
        if right > left and bottom > top:
            faces.append(dict(x=left, y=top, w=right - left, h=bottom - top, score=float(row[-1])))
    return faces


def content_bottom(frame, faces):
    """Avoid a broad light browser/control footer below all prominent faces.

    Require a dark-to-light boundary and a sustained full-width band; a plain
    white studio background does not qualify. Never trim through a face.
    """
    import cv2
    import numpy as np
    if not faces:
        return 1.
    largest = max(f["w"] * f["h"] for f in faces)
    last_face = max(f["y"] + f["h"] for f in faces if f["w"] * f["h"] >= largest * .20)
    small = cv2.resize(frame, (480, 270))
    bright = (cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) > 190).mean(axis=1)
    for row in range(max(162, math.ceil((last_face + .04) * 270)), 243):
        if bright[row] > .65 and np.mean(bright[row:row + 16]) > .65 and np.mean(bright[row - 12:row]) < .35:
            return row / 270
    return 1.


def sampled_frames(source, start, end, cancel, width_limit=960):
    """Read small frames sequentially, at the same timestamps in source/output."""
    import cv2
    from .media import Cancelled, run_ffmpeg
    count = max(1, math.ceil(end - start))
    # Decode the interval once. Repeated random seeks are very slow on screen
    # recordings with long GOPs. The temporary proxy holds only 1 small frame/s.
    with tempfile.TemporaryDirectory(prefix="shorts-framing-") as temporary:
        folder = Path(temporary)
        proxy = folder / "samples.avi"
        run_ffmpeg(["-ss", str(start), "-t", str(end - start), "-i", source, "-an",
                    "-vf", "tpad=stop_mode=clone:stop_duration=1,select='isnan(prev_selected_t)+gte(t-prev_selected_t,0.999)',"
                           f"setpts=N/TB,scale=w='min({width_limit},iw)':h=-2",
                    "-frames:v", str(count), "-filter_threads", "2", "-c:v", "mjpeg", "-q:v", "2",
                    "-threads", "2", "-r", "1", proxy], folder / "sampling.log", cancel)
        capture = cv2.VideoCapture(str(proxy))
        try:
            for index in range(count):
                if cancel():
                    raise Cancelled()
                at = min(float(index), max(0., end - start - .05))
                ok, frame = capture.read()
                if not ok:
                    raise RuntimeError("Не удалось прочитать кадры для умного кадрирования")
                yield at, frame
        finally:
            capture.release()


def sample_clip(source, start, end, cancel):
    import cv2
    if not MODEL.is_file():
        raise RuntimeError("Не найдена модель кадрирования YuNet. Восстановите shorts/assets из комплекта приложения.")
    detector = cv2.FaceDetectorYN.create(str(MODEL), "", (320, 320), .70, .3, 5000)
    capture = cv2.VideoCapture(str(source))
    width, height = int(capture.get(cv2.CAP_PROP_FRAME_WIDTH)), int(capture.get(cv2.CAP_PROP_FRAME_HEIGHT))
    capture.release()
    if width < 2 or height < 2:
        raise RuntimeError("Не удалось определить размер кадров для умного кадрирования")
    samples, previous = [], None
    for at, frame in sampled_frames(source, start, end, cancel):
        signature = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (48, 27))
        cut = previous is not None and float(cv2.absdiff(signature, previous).mean()) > 42
        previous = signature
        faces = detect_faces(frame, detector)
        samples.append({"time": at, "groups": subject_groups(faces, width, height), "cut": cut,
                        "bottom": content_bottom(frame, faces)})
    return samples, width, height


def _even(value):
    return max(2, int(value) // 2 * 2)


def _camera(samples, slot, width, height, count):
    aspect = 9 / (8 if count == 2 else 16)
    boxes = [bounds(s["groups"][slot]) for s in samples]
    # Respect the gap between the two groups: don't show the other participant
    # a second time at the edge of a panel.
    lo, hi = 0., 1.
    if count == 2:
        dividers = [(bounds(s["groups"][0])[2] + bounds(s["groups"][1])[0]) / 2 for s in samples]
        divider = median(dividers)
        lo, hi = (0., divider) if slot == 0 else (divider, 1.)
    footers = [s.get("bottom", 1.) for s in samples]
    content_h = height * (median(footers) if sum(b < 1 for b in footers) > len(footers) / 2 else 1.)
    desired_w = max(max((b[2] - b[0]) * width * 1.3 for b in boxes),
                    median((b[3] - b[1]) * height for b in boxes) * 2.8 * aspect)
    crop_w = _even(min(desired_w, (hi - lo) * width, content_h * aspect))
    crop_h = _even(crop_w / aspect)
    # Keep all heads if a group is too wide for a portrait (e.g. a large panel).
    if any((b[2] - b[0]) * width > crop_w or (b[3] - b[1]) * height > crop_h for b in boxes):
        return None
    anchors = []
    previous = None
    for sample, box in zip(samples, boxes):
        x0, y0, x1, y1 = box
        target_x = (x0 + x1) * width / 2 - crop_w / 2
        # Face above the middle, with room for the torso and gestures.
        target_y = (y0 + y1) * height / 2 - crop_h * .37
        # The face safety interval takes precedence over the smoothing dead zone.
        min_x, max_x = max(lo * width, x1 * width - crop_w), min(hi * width - crop_w, x0 * width)
        min_y, max_y = max(0., y1 * height - crop_h), min(content_h - crop_h, y0 * height)
        target_x = max(min_x, min(max_x, target_x))
        target_y = max(min_y, min(max_y, target_y))
        if previous is not None and not sample.get("cut"):
            px, py = previous
            target_x = px if abs(target_x - px) < width * .012 else px + .45 * (target_x - px)
            target_y = py if abs(target_y - py) < height * .012 else py + .45 * (target_y - py)
            target_x = max(min_x, min(max_x, target_x))
            target_y = max(min_y, min(max_y, target_y))
        previous = (target_x, target_y)
        anchors.append({"time": sample["time"], "x": round(target_x, 3), "y": round(target_y, 3),
                        "cut": bool(sample.get("cut"))})
    return {"width": crop_w, "height": crop_h, "anchors": anchors}


def plan_samples(samples, width, height, duration):
    """Debounce detections and build camera paths without smoothing shot cuts."""
    observations = [{"time": s["time"], "groups": s["groups"]} for s in samples]
    samples = [{**s, "groups": s["groups"]} for s in samples]
    previous, missing = None, 0
    for sample in samples:
        if sample.get("cut"):
            previous, missing = None, 0
        if sample["groups"]:
            previous, missing = sample["groups"], 0
        else:
            missing += 1
            if previous is not None and missing <= 2:
                sample["groups"] = previous
    # A one-frame misdetection must not rearrange a conversation.
    original = [s["groups"] for s in samples]
    for i in range(1, len(samples) - 1):
        if (not samples[i].get("cut") and not samples[i + 1].get("cut")
                and len(original[i - 1]) == len(original[i + 1]) != len(original[i])):
            samples[i]["groups"] = original[i - 1]
    runs = []
    for sample in samples:
        count = len(sample["groups"])
        if not runs or runs[-1][0] != count:
            runs.append((count, [sample]))
        else:
            runs[-1][1].append(sample)
    sections = []
    for index, (count, run) in enumerate(runs):
        cameras = [_camera(run, slot, width, height, count) for slot in range(count)]
        if not count or any(camera is None for camera in cameras):
            mode, cameras = "fit", []
        else:
            mode = "split" if count == 2 else "single"
        sections.append({"start": run[0]["time"],
                         "end": runs[index + 1][1][0]["time"] if index + 1 < len(runs) else duration,
                         "mode": mode, "cameras": cameras})
    return {"version": 2, "width": width, "height": height, "duration": duration, "sections": sections,
            "observations": observations,
            "fallback": any(s["mode"] == "fit" for s in sections)}


def plan_framing(source, start, end, cancel=lambda: False):
    samples, width, height = sample_clip(source, start, end, cancel)
    return plan_samples(samples, width, height, end - start)


def _motion(anchors, axis, origin):
    # Expressions use local section time. Crop evaluates x/y once per frame.
    expression = f"{anchors[-1][axis]:.3f}"
    for left, right in reversed(list(zip(anchors, anchors[1:]))):
        t0, t1 = left["time"] - origin, right["time"] - origin
        value = f"{left[axis]:.3f}"
        if not right.get("cut"):
            value += f"+({right[axis] - left[axis]:.3f})*clip((t-{t0:.3f})/{max(.001, t1-t0):.3f},0,1)"
        expression = f"if(lt(t,{t1:.3f}),{value},{expression})"
    return expression


def framing_graph(plan):
    """Return an FFmpeg graph ending in [vertical], before common subtitles."""
    sections = plan["sections"]
    if not sections:
        raise ValueError("Пустой план кадрирования")
    pieces = []
    if len(sections) > 1:
        pieces.append(f"[0:v:0]setpts=PTS-STARTPTS,split={len(sections)}" +
                      "".join(f"[source{i}]" for i in range(len(sections))))
    for i, section in enumerate(sections):
        source = f"[source{i}]" if len(sections) > 1 else "[0:v:0]"
        pieces.append(f"{source}trim=start={section['start']:.3f}:end={section['end']:.3f},setpts=PTS-STARTPTS,fps=30[scene{i}]")
        if section["mode"] == "fit":
            pieces.append(f"[scene{i}]split=2[bg{i}][fg{i}]")
            pieces.append(f"[bg{i}]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=12:2,scale=1080:1920[back{i}]")
            pieces.append(f"[fg{i}]scale=1080:1920:force_original_aspect_ratio=decrease:force_divisible_by=2[front{i}]")
            pieces.append(f"[back{i}][front{i}]overlay=(W-w)/2:(H-h)/2,setsar=1[section{i}]")
            continue
        count = len(section["cameras"])
        if count == 2:
            pieces.append(f"[scene{i}]split=2[person{i}a][person{i}b]")
        for slot, camera in enumerate(section["cameras"]):
            label = f"[person{i}{'ab'[slot]}]" if count == 2 else f"[scene{i}]"
            x = _motion(camera["anchors"], "x", section["start"])
            y = _motion(camera["anchors"], "y", section["start"])
            output = f"panel{i}{slot}" if count == 2 else f"section{i}"
            pieces.append(f"{label}crop={camera['width']}:{camera['height']}:x='{x}':y='{y}',"
                          f"scale=1080:{960 if count == 2 else 1920},setsar=1[{output}]")
        if count == 2:
            pieces.append(f"[panel{i}0][panel{i}1]vstack=inputs=2[section{i}]")
    if len(sections) == 1:
        pieces.append("[section0]null[vertical]")
    else:
        pieces.append("".join(f"[section{i}]" for i in range(len(sections))) +
                      f"concat=n={len(sections)}:v=1:a=0[vertical]")
    return ";".join(pieces) + ";"
