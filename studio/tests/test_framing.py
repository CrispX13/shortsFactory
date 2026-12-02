import json
import subprocess

import cv2
import numpy as np
import pytest

from shorts.config import Settings
from shorts.framing import MODEL, content_bottom, detect_faces, framing_graph, plan_framing, plan_samples, subject_groups
from shorts.media import Cancelled, ffmpeg, probe, render, run_ffmpeg


def face(x, y=.20, w=.12, h=.24, score=.95):
    return dict(x=x, y=y, w=w, h=h, score=score)


def sample(t, groups, cut=False):
    return {"time": t, "groups": groups, "cut": cut}


def test_main_groups_include_two_adjacent_guests_and_ignore_background_portraits():
    guests = [face(.04, w=.15, h=.29), face(.32, w=.14, h=.34)]
    host = face(.70, y=.35, w=.071, h=.164)
    background = [face(.77, y=.22, w=.039, h=.082), face(.86, w=.033, h=.074)]
    groups = subject_groups([*guests, host, *background], 960, 540)
    assert groups == [guests, [host]]
    assert subject_groups([face(.4)], 1920, 1080) == [[face(.4)]]
    assert len(subject_groups([face(.1), face(.78)], 1920, 1080)) == 2


def test_wall_portrait_is_not_promoted_when_one_guest_moves_away():
    guest = face(.29, w=.069, h=.157)
    host = face(.69, y=.38, w=.083, h=.191)
    poster = face(.65, y=.20, w=.046, h=.094)
    assert subject_groups([guest, host, poster], 960, 540) == [[guest], [host]]


def test_tracking_preserves_faces_and_does_not_flip_for_one_missed_detection():
    left, right = [face(.02)], [face(.80)]
    plan = plan_samples([sample(0, [left, right]), sample(1, [left]), sample(2, [left, right]),
                         sample(3, []), sample(4, [left, right])], 1920, 1080, 5)
    assert len(plan["sections"]) == 1
    section = plan["sections"][0]
    assert section["mode"] == "split"
    for camera, group in zip(section["cameras"], [left, right]):
        f = group[0]
        for anchor in camera["anchors"]:
            assert 0 <= anchor["x"] <= 1920 - camera["width"]
            assert 0 <= anchor["y"] <= 1080 - camera["height"]
            assert anchor["x"] <= f["x"] * 1920 + 1
            assert anchor["x"] + camera["width"] >= (f["x"] + f["w"]) * 1920 - 1


def test_lost_faces_fall_back_to_full_frame_instead_of_center_crop():
    plan = plan_samples([sample(i, []) for i in range(5)], 1920, 1080, 5)
    assert plan["fallback"]
    assert plan["sections"][0]["mode"] == "fit"
    assert "boxblur" in framing_graph(plan)
    # Do not keep following the old speaker across a scene cut without a face.
    plan = plan_samples([sample(0, [[face(.1)]]), sample(1, [], True), sample(2, [])], 1920, 1080, 3)
    assert plan["sections"][-1]["mode"] == "fit"


def test_camera_holds_small_movement_and_jumps_on_shot_cut():
    values = [sample(0, [[face(.1)]]), sample(1, [[face(.105)]]),
              sample(2, [[face(.70)]], True)]
    plan = plan_samples(values, 1920, 1080, 3)
    anchors = plan["sections"][0]["cameras"][0]["anchors"]
    assert anchors[0]["x"] == anchors[1]["x"]
    assert anchors[2]["x"] > anchors[1]["x"] + 700


def test_bundled_detector_runs_without_network_and_blank_frame_has_no_faces():
    detector = cv2.FaceDetectorYN.create(str(MODEL), "", (640, 360), .70)
    assert detect_faces(np.zeros((360, 640, 3), dtype=np.uint8), detector) == []


def test_browser_controls_below_faces_are_excluded_but_white_studio_is_not():
    frame = np.zeros((540, 960, 3), dtype=np.uint8)
    frame[398:530] = 240
    faces = [face(.05), face(.7, y=.35)]
    bottom = content_bottom(frame, faces)
    assert .73 <= bottom <= .75
    values = [{**sample(t, [[faces[0]], [faces[1]]]), "bottom": bottom} for t in range(3)]
    plan = plan_samples(values, 960, 540, 3)
    for camera in plan["sections"][0]["cameras"]:
        assert all(anchor["y"] + camera["height"] <= bottom * 540 + 1 for anchor in camera["anchors"])
    assert content_bottom(np.full((540, 960, 3), 240, dtype=np.uint8), faces) == 1.


@pytest.fixture
def colored_source(tmp_path):
    source = tmp_path / "source with spaces.mp4"
    run_ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=640x360:r=30:d=1.8,drawbox=x=320:y=0:w=320:h=360:color=green:t=fill",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=1.8", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", source], tmp_path / "source.log")
    return source


def test_sampling_is_limited_to_clip_and_can_cancel(colored_source):
    plan = plan_framing(colored_source, .2, 1.6)
    assert plan["duration"] == pytest.approx(1.4)
    assert plan["sections"][0]["mode"] == "fit"
    with pytest.raises(Cancelled):
        plan_framing(colored_source, 0, 1, lambda: True)


def test_real_render_switches_single_split_full_frame_without_losing_audio_or_time(tmp_path, colored_source, monkeypatch):
    import shorts.framing as framing
    single = plan_samples([sample(0, [[face(.12)]])], 640, 360, .6)["sections"][0]
    split = plan_samples([sample(.6, [[face(.12)], [face(.76)]])], 640, 360, 1.2)["sections"][0]
    full = {"start": 1.2, "end": 1.8, "mode": "fit", "cameras": []}
    plan = {"width": 640, "height": 360, "sections": [single, split, full]}
    monkeypatch.setattr(framing, "plan_framing", lambda *args: plan)
    words = [{"start": 0, "end": 1.8, "text": "Проверка"}]
    render(colored_source, {"start": 0, "end": 1.8}, words, tmp_path, "clip_01", "smart", lambda: False)
    output = tmp_path / "clip_01.mp4"
    info = probe(output)
    assert (info["width"], info["height"], info["has_audio"]) == (1080, 1920, True)
    assert info["duration"] == pytest.approx(1.8, abs=.10)
    decoded = subprocess.run([ffmpeg(), "-v", "error", "-i", str(output), "-f", "null", "-"], capture_output=True)
    assert decoded.returncode == 0 and not decoded.stderr
    capture = cv2.VideoCapture(str(output))
    try:
        capture.set(cv2.CAP_PROP_POS_MSEC, 300)
        ok, frame = capture.read()
        assert ok and frame[650, 540, 2] > frame[650, 540, 1] * 2
        capture.set(cv2.CAP_PROP_POS_MSEC, 900)
        ok, frame = capture.read()
        assert ok
        assert frame[450, 540, 2] > frame[450, 540, 1] * 2  # left guest on top
        assert frame[1300, 540, 1] > frame[1300, 540, 2] * 2  # right guest below
        capture.set(cv2.CAP_PROP_POS_MSEC, 1500)
        ok, frame = capture.read()
        assert ok
        assert frame[960, 100, 2] > frame[960, 100, 1] * 2
        assert frame[960, 980, 1] > frame[960, 980, 2] * 2
    finally:
        capture.release()
    assert json.loads((tmp_path / "clip_01.framing.json").read_text("utf-8"))["sections"] == plan["sections"]


def test_smart_layout_is_valid_and_old_jobs_keep_their_layout():
    assert Settings(layout="smart").layout == "smart"
    assert Settings(layout="crop").layout == "crop"
