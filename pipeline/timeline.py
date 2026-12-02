"""Монтажные интервалы в секундах исходника."""
import math

from .reframe import Shot
from .utils import PipelineError


def intervals(items, start, end, *, framing=False):
    if not isinstance(items, list) or len(items) > 24:
        raise PipelineError("Допустимо до 24 интервалов каждого типа")
    result = []
    for item in items:
        a, b = round(float(item["start"]), 3), round(float(item["end"]), 3)
        if not math.isfinite(a) or not math.isfinite(b) or not start <= a < b <= end or b - a < 0.0799:
            raise PipelineError("Интервал должен лежать внутри клипа и длиться от 0,08 с")
        mode = item.get("mode") if framing else None
        if framing and mode not in ("wide", "left", "center", "right", "stack"):
            raise PipelineError("Неизвестный вариант кадра")
        result.append({"start": a, "end": b, **({"mode": mode} if framing else {})})
    result.sort(key=lambda i: i["start"])
    if any(a["end"] > b["start"] for a, b in zip(result, result[1:])):
        raise PipelineError("Интервалы одного типа не должны пересекаться")
    return result


def retained(start, end, cuts):
    cursor = start
    kept = []
    for cut in cuts:
        if cut["start"] > cursor:
            kept.append((cursor - start, cut["start"] - start))
        cursor = cut["end"]
    if cursor < end:
        kept.append((cursor - start, end - start))
    if sum(b - a for a, b in kept) < 0.5 or any(b - a < 0.0799 for a, b in kept):
        raise PipelineError("После вырезов нужно оставить от 0,5 с; каждый кусок — от 0,08 с")
    return kept


def override_shots(shots, edits, start, duration, fallback):
    anchors = {"wide": (), "left": ((0.25, 0.5),), "center": ((0.5, 0.5),),
               "right": ((0.75, 0.5),), "stack": ((0.25, 0.25), (0.75, 0.25))}
    original = shots or [Shot(0, duration, fallback)]
    changes = [Shot(i["start"] - start, i["end"] - start, anchors[i["mode"]]) for i in edits]
    points = sorted({0, duration, *(p for shot in [*original, *changes] for p in (shot.start, shot.end))})
    result = []
    for a, b in zip(points, points[1:]):
        if b - a < 0.00001:
            continue
        t = (a + b) / 2
        centers = next((s.centers for s in [*changes, *original] if s.start <= t < s.end), fallback)
        if result and result[-1].centers == centers:
            result[-1] = Shot(result[-1].start, b, centers)
        else:
            result.append(Shot(a, b, centers))
    return result
