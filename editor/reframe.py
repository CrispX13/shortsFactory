"""Выбор стабильного вертикального кадра для каждого плана."""
from __future__ import annotations

import logging
import subprocess
from dataclasses import dataclass
from pathlib import Path
from statistics import median

LOG = logging.getLogger("shorts")
MODEL = Path(__file__).with_name("assets") / "face_detection_yunet_2023mar.onnx"


@dataclass(frozen=True)
class Shot:
    start: float
    end: float
    centers: tuple[tuple[float, float], ...]

    @property
    def mode(self) -> str:
        return ("blur", "crop", "stack")[len(self.centers)]


def _layout(samples: list[list[tuple[float, float, float]]],
            source_aspect: float, output_aspect: float) -> tuple[tuple[float, float], ...]:
    if samples and sum(len(row) > 2 for row in samples) >= len(samples) * 0.3:
        return ()
    # Два лица, которые не помещаются вместе в вертикальный кадр.
    crop_width = min(1.0, output_aspect / source_aspect)
    pairs = [row for row in samples if len(row) == 2 and row[1][0] - row[0][0] > crop_width * 0.78]
    if source_aspect >= 1.4 and len(pairs) >= max(2, len(samples) * 0.28):
        centers = tuple((median(row[i][0] for row in pairs), median(row[i][1] for row in pairs))
                        for i in range(2))
        # Пара должна быть устойчивой. При смене участников или сильном движении оставляем общий план.
        if all(max(abs(row[i][0] - centers[i][0]) for row in pairs) < crop_width * 0.33
               for i in range(2)):
            return centers

    faces = [face for row in samples for face in row]
    if not faces or sum(bool(row) for row in samples) < len(samples) * 0.45:
        return ()
    center = (median(face[0] for face in faces), median(face[1] for face in faces))
    if max(abs(x - center[0]) for x, _, _ in faces) > crop_width * 0.37:
        return ()
    # Маленькое лицо в общем плане может быть одним из нескольких видимых участников.
    if source_aspect > 1.2 and median(height for _, _, height in faces) < 0.145:
        return ()
    return (center,)


def analyze(ffmpeg: str, source: Path, start: float, duration: float,
            width: int, height: int, output_aspect: float, *, fps: int, stack: bool) -> list[Shot]:
    """Вернуть планы с координатами лиц от 0 до 1. Пустые координаты означают общий кадр."""
    fallback = [Shot(0, duration, ())]
    try:
        import cv2
        import numpy as np
    except ImportError:
        LOG.warning("OpenCV не доступен, использую общий кадр")
        return fallback

    if width <= 0 or height <= 0 or not MODEL.is_file():
        return fallback
    source_aspect = width / height
    if abs(source_aspect / output_aspect - 1) < 0.035:
        return [Shot(0, duration, ((0.5, 0.5),))]

    scale = min(1, 480 / max(width, height))
    aw, ah = max(32, round(width * scale)), max(32, round(height * scale))
    filters = f"fps={fps}:start_time=0:round=near,scale={aw}:{ah}:flags=bilinear"
    cmd = [ffmpeg, "-nostdin", "-v", "error", "-ss", str(start), "-t", str(duration),
           "-i", str(source), "-map", "0:V:0", "-an", "-vf", filters, "-pix_fmt", "bgr24",
           "-threads", "1", "-f", "rawvideo", "pipe:1"]
    try:
        detector = cv2.FaceDetectorYN.create(str(MODEL), "", (aw, ah), 0.70, 0.30, 50)
        shots = []
        samples = []
        previous = None
        boundary = 0.0
        frame_size = aw * ah * 3
        scan_every = max(1, round(fps / 3.125))
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as process:
            i = 0
            while len(raw := process.stdout.read(frame_size)) == frame_size:
                frame = np.frombuffer(raw, np.uint8).reshape((ah, aw, 3))
                gray = cv2.resize(cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY), (48, 32))
                stamp = i / fps
                cut = False
                if previous is not None:
                    lit = np.maximum(gray, previous) > 24
                    delta = cv2.absdiff(gray, previous)
                    cut = bool(lit.any() and delta[lit].mean() > 28)
                previous = gray
                if cut and stamp - boundary >= 0.20:
                    centers = _layout(samples, source_aspect, output_aspect)
                    shots.append(Shot(boundary, stamp, centers if stack or len(centers) < 2 else ()))
                    samples = []
                    boundary = stamp
                if cut or i % scan_every == 0:
                    _, faces = detector.detect(frame)
                    ranked = sorted(faces, key=lambda face: face[-1], reverse=True) if faces is not None else []
                    centers = [((x + w / 2) / aw, (y + h / 2) / ah, h / ah)
                               for x, y, w, h, *_ in ranked[:4] if h / ah > 0.055]
                    samples.append(sorted(centers))
                i += 1
            if process.wait() or not i:
                return fallback
        centers = _layout(samples, source_aspect, output_aspect)
        if duration > boundary:
            shots.append(Shot(boundary, duration, centers if stack or len(centers) < 2 else ()))
        return shots or fallback
    except (OSError, cv2.error, ValueError) as exc:
        LOG.warning("не удалось проанализировать планы (%s), использую общий кадр", exc)
        return fallback
