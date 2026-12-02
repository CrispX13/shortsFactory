"""Bounded visual feedback: compare source subjects to the encoded composition.

Geometry checks run on every observed source frame; YuNet also checks selected
encoded frames. This is a composition check, not a guarantee of editorial taste.
"""
from __future__ import annotations

from copy import deepcopy
import math
import time

from .framing import MODEL, detect_faces, sampled_frames


def camera_at(camera, at):
    anchors = camera["anchors"]
    left = anchors[0]
    for right in anchors[1:]:
        if at < right["time"]:
            ratio = 0. if right.get("cut") else max(0., min(1., (at-left["time"]) / (right["time"]-left["time"])))
            return tuple(left[axis] + ratio * (right[axis]-left[axis]) for axis in ("x", "y"))
        left = right
    return left["x"], left["y"]


def section_at(plan, at):
    for index, section in enumerate(plan["sections"]):
        if section["start"] <= at < section["end"]:
            return index, section
    return len(plan["sections"])-1, plan["sections"][-1]


def project_faces(plan, at, groups):
    """Project every observed subject, including ones the crop might omit."""
    _, section = section_at(plan, at)
    width, height = plan["width"], plan["height"]
    expected = []
    for face in [face for group in groups for face in group]:
        if section["mode"] == "fit":
            scale = min(1080/width, 1920/height)
            expected.append({"x": ((1080-width*scale)/2 + face["x"]*width*scale)/1080,
                             "y": ((1920-height*scale)/2 + face["y"]*height*scale)/1920,
                             "w": face["w"]*width*scale/1080, "h": face["h"]*height*scale/1920,
                             "coverage": 1., "padding": 1.})
            continue
        candidates = []
        count = len(section["cameras"])
        for slot, camera in enumerate(section["cameras"]):
            x, y = camera_at(camera, at)
            cw, ch = camera["width"], camera["height"]
            fx, fy, fw, fh = face["x"]*width, face["y"]*height, face["w"]*width, face["h"]*height
            area = max(0., min(x+cw, fx+fw)-max(x, fx)) * max(0., min(y+ch, fy+fh)-max(y, fy))
            # Small headroom/side margins, bounded by what exists in the source.
            px0, py0 = max(0., fx-fw*.06), max(0., fy-fh*.10)
            px1, py1 = min(width, fx+fw*1.06), min(height, fy+fh*1.04)
            padded = max(0., min(x+cw, px1)-max(x, px0)) * max(0., min(y+ch, py1)-max(y, py0))
            candidates.append({"x": (fx-x)/cw, "y": ((fy-y)/ch+slot)/count,
                               "w": fw/cw, "h": fh/ch/count, "coverage": area/(fw*fh),
                               "padding": padded/max(1., (px1-px0)*(py1-py0))})
        expected.append(max(candidates, key=lambda box: box["coverage"]))
    return expected


def _matches(expected, found):
    x0, y0 = max(expected["x"], found["x"]), max(expected["y"], found["y"])
    x1, y1 = min(expected["x"]+expected["w"], found["x"]+found["w"]), min(expected["y"]+expected["h"], found["y"]+found["h"])
    overlap = max(0., x1-x0)*max(0., y1-y0)
    return overlap / max(1e-8, min(expected["w"]*expected["h"], found["w"]*found["h"])) >= .35


def assess_frame(plan, at, groups, detected=None):
    issues = []
    remaining = list(detected or [])
    for expected in project_faces(plan, at, groups):
        if expected["coverage"] < .985 or expected["padding"] < .96:
            issues.append("clipped_subject")
        if detected is not None:
            match = next((i for i, found in enumerate(remaining) if _matches(expected, found)), None)
            if match is None:
                issues.append("subject_not_confirmed")
            else:
                remaining.pop(match)
    return sorted(set(issues))


def confirm_faces(frame, expected, detector):
    """Recheck small/dark faces close up before paying for a second encode."""
    import cv2
    detected = detect_faces(frame, detector)
    height, width = frame.shape[:2]
    missing = [box for box in expected if not any(_matches(box, found) for found in detected)]
    for box in missing[:4]:
        x0, y0 = max(0, int((box["x"]-box["w"]*.65)*width)), max(0, int((box["y"]-box["h"]*.65)*height))
        x1, y1 = min(width, math.ceil((box["x"]+box["w"]*1.65)*width)), min(height, math.ceil((box["y"]+box["h"]*1.65)*height))
        if x1-x0 < 8 or y1-y0 < 8:
            continue
        region = frame[y0:y1, x0:x1]
        scale = max(1., min(3., 256/min(region.shape[:2])))
        enlarged = cv2.resize(region, (round(region.shape[1]*scale), round(region.shape[0]*scale)))
        local = detect_faces(enlarged, detector)
        if not local:
            # Darkness is common in webcam streams. This is used only for
            # verification; never alter the colours of the delivered video.
            lab = cv2.cvtColor(enlarged, cv2.COLOR_BGR2LAB)
            lab[:, :, 0] = cv2.createCLAHE(clipLimit=2., tileGridSize=(8, 8)).apply(lab[:, :, 0])
            local = detect_faces(cv2.cvtColor(lab, cv2.COLOR_LAB2BGR), detector)
        for found in local:
            detected.append({**found, "x": (x0+found["x"]*(x1-x0))/width,
                             "y": (y0+found["y"]*(y1-y0))/height,
                             "w": found["w"]*(x1-x0)/width, "h": found["h"]*(y1-y0)/height})
    return detected


def geometry_issues(plan):
    problems = []
    for observation in plan.get("observations", []):
        issues = assess_frame(plan, observation["time"], observation["groups"])
        if issues:
            problems.append({"time": observation["time"], "reasons": issues})
    return problems


def repair_plan(plan, issues):
    """Use a full shot only near trouble, preserving the other close-ups.

    Full-width fit is a conservative final repair; avoids costly blind retries
    with essentially the same detection and never crops away a known person.
    """
    repaired = deepcopy(plan)
    intervals = [(max(0., issue["time"]-1.), min(plan["duration"], issue["time"]+2.)) for issue in issues]
    sections = []
    for section in repaired["sections"]:
        cuts = {section["start"], section["end"]}
        for start, end in intervals:
            if start < section["end"] and end > section["start"]:
                cuts.update((max(start, section["start"]), min(end, section["end"])))
        cuts = sorted(cuts)
        for start, end in zip(cuts, cuts[1:]):
            item = {**deepcopy(section), "start": start, "end": end}
            if any(left < end and right > start for left, right in intervals):
                item.update(mode="fit", cameras=[])
            if sections and sections[-1]["mode"] == item["mode"] == "fit":
                sections[-1]["end"] = end
            else:
                sections.append(item)
    repaired.update(sections=sections, fallback=any(s["mode"] == "fit" for s in sections))
    return repaired


def inspect_render(video, plan, cancel=lambda: False):
    import cv2
    started = time.monotonic()
    observations = plan.get("observations", [])
    if not observations:
        return {"status": "needs_review", "issues": [], "checked_frames": 0,
                "reason": "no_source_observations", "seconds": 0.}
    # Every two seconds + both sides of layout transitions + first/last samples.
    indices = {0, len(observations)-1, *range(0, len(observations), 2)}
    for section in plan["sections"][1:]:
        boundary = section["start"]
        nearest = min(range(len(observations)), key=lambda i: abs(observations[i]["time"]-boundary))
        indices.update((max(0, nearest-1), nearest))
    times = {round(observations[i]["time"]) for i in indices}
    detector = cv2.FaceDetectorYN.create(str(MODEL), "", (320, 320), .65, .3, 5000)
    problems = geometry_issues(plan)
    checked = confirmed = uncertain = 0
    for at, frame in sampled_frames(video, 0., plan["duration"], cancel, width_limit=720):
        if round(at) not in times:
            continue
        observation = min(observations, key=lambda item: abs(item["time"]-at))
        checked += 1
        if not observation["groups"]:
            uncertain += 1
            continue
        detected = confirm_faces(frame, project_faces(plan, at, observation["groups"]), detector)
        issues = assess_frame(plan, at, observation["groups"], detected)
        if issues:
            problems.append({"time": round(at, 3), "reasons": issues})
        else:
            confirmed += 1
    # Missing samples are not a successful verification.
    status = "passed" if not problems and confirmed and not uncertain and checked == len(times) else "needs_review"
    return {"status": status, "issues": problems, "checked_frames": checked,
            "confirmed_frames": confirmed, "uncertain_frames": uncertain,
            "seconds": round(time.monotonic()-started, 3)}
