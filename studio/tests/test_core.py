from pathlib import Path

import pytest

from shorts.analysis import analyze, non_overlapping, validate_candidate, windows
from shorts.config import Settings
from shorts.media import Cancelled, caption_groups, group_words, probe, render, run_ffmpeg, stamp, write_captions
from shorts.store import Store


def segments(count=20):
    return [{"id": i, "start": i * 5.0, "end": (i + 1) * 5.0,
             "text": f"Реплика {i}. ", "words": [{"start": i * 5., "end": (i + 1) * 5., "text": f" Слово{i}"}]} for i in range(count)]


def candidate(first=0, last=6, **extra):
    return {"start_id": first, "end_id": last, "title": "История", "description": "Описание",
            "reason": "Законченная мысль", "score": 85, **extra}


def test_model_ids_cannot_invent_timestamps_or_invalid_lengths():
    by_id = {s["id"]: s for s in segments()}
    options = Settings()
    assert validate_candidate(candidate(), by_id, options)["end"] == 35
    for item in [candidate(-1), candidate(0, 99), candidate(7, 1), candidate(0, 2), candidate(0, 15),
                 candidate(True, 7), candidate(score=float("nan")), candidate(title="")]:
        assert validate_candidate(item, by_id, options) is None


def test_overlap_filter_preserves_editorial_order_and_limit():
    values = [{"start": 0, "end": 40}, {"start": 30, "end": 65}, {"start": 40, "end": 75}, {"start": 80, "end": 115}]
    assert non_overlapping(values, 2) == [values[0], values[2]]


def test_chunking_has_coverage_overlap_and_terminates():
    source = [{**s, "text": "А" * 100} for s in segments(100)]
    chunks = windows(source, max_chars=3000)
    assert {s["id"] for chunk in chunks for s in chunk} == set(range(100))
    assert len(chunks) < 100
    for before, after in zip(chunks, chunks[1:]):
        assert before[-1]["id"] >= after[0]["id"]
        assert after[0]["id"] > before[0]["id"]


def test_analyze_retries_bad_ranges_and_ranks_with_real_model_protocol(tmp_path):
    class FakeModel:
        calls = 0
        def request(self, prompt, schema):
            self.calls += 1
            if self.calls == 1:
                return {"topic": "Бизнес", "summary": "История", "highlights": [candidate(0, 90)]}
            if "selected_ids" in schema["properties"]:
                return {"topic": "Бизнес", "summary": "Уроки", "selected_ids": [0, 1, 0, 999]}
            return {"topic": "Бизнес", "summary": "Истории", "highlights": [candidate(), candidate(8, 14)]}
    model = FakeModel()
    result = analyze({"segments": segments()}, Settings(), tmp_path, lambda *a: None, lambda: False, lm=model)
    assert model.calls == 3
    assert len(result["clips"]) == 2
    assert result["clips"][1]["start"] == 40
    assert result["warnings"]
    result2 = analyze({"segments": segments()}, Settings(), tmp_path, lambda *a: None, lambda: False, lm=model)
    assert result2 == result
    assert model.calls == 3


def test_caption_times_are_relative_and_clamped_and_ass_is_escaped(tmp_path):
    words = [{"start": 9, "end": 11, "text": " Привет{\\pos(0,0)}"},
             {"start": 11.2, "end": 13, "text": " мир"}, {"start": 14, "end": 16, "text": " конец."}]
    groups = caption_groups(words, 10, 15)
    assert groups[0][0]["start"] == 0
    assert groups[-1][-1]["end"] == 5
    write_captions(words, 10, 15, tmp_path, "clip_01", banner_text="Кто и зачем говорит в этом отрывке", banner_seconds=3)
    ass = (tmp_path / "clip_01.ass").read_text("utf-8-sig")
    assert "{\\pos" not in ass
    assert "0:00:00.00" in ass
    assert "Style: Banner,Arial Black,78," in ass
    assert "Dialogue: 1,0:00:00.00,0:00:03.00,Banner," in ass
    assert "00:00:00,000" in (tmp_path / "clip_01.srt").read_text("utf-8-sig")
    assert stamp(59.9999) == "00:01:00,000"


def test_store_dedup_and_restart_recovery(tmp_path):
    source = tmp_path / "video.mp4"
    source.write_bytes(b"test")
    store = Store(tmp_path / "jobs.sqlite3")
    first = store.enqueue(source, Settings().model_dump(exclude={"api_key"}))
    assert store.enqueue(source, {}) == first
    store.update(first, status="running", progress=44)
    store.recover()
    assert store.next_job()["id"] == first
    assert store.get(first)["progress"] == 44
    source.write_bytes(b"different video")
    assert store.enqueue(source, {}) != first


@pytest.mark.parametrize("layout", ["crop", "blur"])
def test_real_ffmpeg_vertical_render_and_subtitles(tmp_path, layout):
    source = tmp_path / "source with spaces.mp4"
    run_ffmpeg(["-f", "lavfi", "-i", "color=c=0x284444:s=640x360:r=30:d=2", "-f", "lavfi", "-i", "sine=frequency=400:duration=2",
                "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest", source], tmp_path / "source.log")
    clip = {"start": 0.2, "end": 1.6}
    words = [{"start": 0.3, "end": 0.8, "text": " Проверка"}, {"start": 0.9, "end": 1.5, "text": " субтитров"}]
    actual = render(source, clip, words, tmp_path, "clip_01", layout, lambda: False)
    assert actual["has_audio"]
    assert actual["width"] == 1080 and actual["height"] == 1920
    assert abs(actual["duration"] - 1.4) < 0.2
    assert not (tmp_path / "clip_01.partial.mp4").exists()


def test_ffmpeg_cancel_does_not_leave_running_process(tmp_path):
    with pytest.raises(Cancelled):
        run_ffmpeg(["-re", "-f", "lavfi", "-i", "color=duration=60", "-f", "null", "-"], tmp_path / "cancel.log", lambda: True)
