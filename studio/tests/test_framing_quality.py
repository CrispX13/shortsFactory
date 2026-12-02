from copy import deepcopy
import json

import cv2
import numpy as np
import pytest

import shorts.framing_quality as quality
from shorts.framing import plan_samples
from shorts.media import Cancelled, probe, render, run_ffmpeg


def face(x=.12, y=.2, w=.12, h=.24):
    return dict(x=x, y=y, w=w, h=h, score=.95)


def plan(duration=6):
    return plan_samples([{"time": float(t), "groups": [[face()]], "cut": False} for t in range(duration)], 640, 360, duration)


def test_quality_checks_every_source_subject_even_if_original_crop_lost_one():
    value = plan()
    observation = value["observations"][2]
    observation["groups"].append([face(.80)])
    issues = quality.geometry_issues(value)
    assert any(item["time"] == 2 and "clipped_subject" in item["reasons"] for item in issues)
    assert quality.assess_frame(value, 2, observation["groups"], []) == ["clipped_subject", "subject_not_confirmed"]


def test_raw_source_observations_survive_planner_debouncing():
    values = [{"time": 0., "groups": [[face()]]},
              {"time": 1., "groups": [[face()], [face(.8)]]},
              {"time": 2., "groups": [[face()]]}]
    value = plan_samples(values, 640, 360, 3)
    assert len(value["sections"]) == 1  # camera ignores a one-frame layout flip
    assert len(value["observations"][1]["groups"]) == 2  # reviewer does not
    assert quality.geometry_issues(value)


def test_neural_confirmation_must_match_positions_and_distinct_people():
    value = plan_samples([{"time": 0., "groups": [[face()], [face(.8)]]}], 640, 360, 1)
    expected = quality.project_faces(value, 0., value["observations"][0]["groups"])
    assert quality.assess_frame(value, 0., value["observations"][0]["groups"], expected) == []
    assert "subject_not_confirmed" in quality.assess_frame(value, 0., value["observations"][0]["groups"], [expected[0]])
    assert "subject_not_confirmed" in quality.assess_frame(value, 0., value["observations"][0]["groups"], [face(.5, .9)])


def test_repair_preserves_good_closeups_and_only_changes_problem_intervals():
    value = plan(10)
    original = deepcopy(value)
    fixed = quality.repair_plan(value, [{"time": 4., "reasons": ["clipped_subject"]}])
    assert value == original
    assert [(s["start"], s["end"], s["mode"]) for s in fixed["sections"]] == [(0., 3., "single"), (3., 6., "fit"), (6., 10., "single")]
    assert not quality.assess_frame(fixed, 4, [[face(.8)]])


def test_incomplete_or_uncertain_neural_check_is_not_reported_as_pass(monkeypatch):
    value = plan()
    frame = np.zeros((360, 640, 3), dtype=np.uint8)
    monkeypatch.setattr(quality, "sampled_frames", lambda *args, **kwargs: iter([(0., frame)]))
    expected = quality.project_faces(value, 0, [[face()]])
    monkeypatch.setattr(quality, "detect_faces", lambda *args: expected)
    result = quality.inspect_render("not-opened.mp4", value)
    assert result["checked_frames"] == 1
    assert result["status"] == "needs_review"
    monkeypatch.setattr(quality, "sampled_frames", lambda *args, **kwargs: iter([(float(i), frame) for i in range(6)]))
    result = quality.inspect_render("not-opened.mp4", value)
    assert result["status"] == "passed"
    assert result["confirmed_frames"] == 4
    monkeypatch.setattr(quality, "detect_faces", lambda *args: [])
    assert quality.inspect_render("not-opened.mp4", value)["status"] == "needs_review"


@pytest.mark.parametrize("second_pass", ["passed", "needs_review", "cancelled"])
def test_real_encoding_repairs_once_and_rechecks_before_publishing(tmp_path, monkeypatch, second_pass):
    import shorts.framing as framing
    source = tmp_path / "source.mp4"
    run_ffmpeg(["-f", "lavfi", "-i", "color=c=red:s=640x360:r=30:d=1.2", "-f", "lavfi", "-i", "sine=duration=1.2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", source], tmp_path / "source.log")
    value = plan(2)
    value["duration"] = value["sections"][-1]["end"] = 1.2
    monkeypatch.setattr(framing, "plan_framing", lambda *args: value)
    calls = []
    def inspection(video, current_plan, cancel):
        assert video.name.endswith('.partial.mp4') and video.exists()
        calls.append(current_plan)
        if len(calls) == 2 and second_pass == "cancelled":
            raise Cancelled()
        return {"status": second_pass if len(calls) == 2 else "needs_review",
                "issues": [] if len(calls) == 2 and second_pass == "passed" else [{"time": .5, "reasons": ["subject_not_confirmed"]}],
                "checked_frames": 2, "seconds": .1}
    monkeypatch.setattr(quality, "inspect_render", inspection)
    if second_pass == "cancelled":
        with pytest.raises(Cancelled):
            render(source, {"start": 0., "end": 1.2}, [], tmp_path, "clip_01", "smart", lambda: False)
        assert not (tmp_path / "clip_01.mp4").exists()
    else:
        render(source, {"start": 0., "end": 1.2}, [], tmp_path, "clip_01", "smart", lambda: False)
        report = json.loads((tmp_path / "clip_01.quality.json").read_text('utf-8'))
        assert report["render_attempts"] == 2 and report["repaired"]
        assert report["status"] == second_pass
        assert report["verification_seconds"] == .2
        assert probe(tmp_path / "clip_01.mp4")["duration"] == pytest.approx(1.2, abs=.1)
    assert len(calls) == 2  # Never loop indefinitely on a difficult face.
    assert calls[1]["sections"][0]["mode"] == "fit"
