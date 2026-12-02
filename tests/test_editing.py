import tempfile
import unittest
from pathlib import Path

from pipeline.config import Config
from pipeline.reframe import _layout
from pipeline.select import select_heuristic
from pipeline.state import State
from pipeline.subtitles import _ts, build_ass
from pipeline.reframe import Shot
from pipeline.timeline import intervals, override_shots, retained
from pipeline.utils import PipelineError

ROOT = Path(__file__).resolve().parents[1]


class TimelineTests(unittest.TestCase):
    def test_removed_intervals_leave_ordered_source_spans(self):
        cuts = intervals([{"start": 14, "end": 15}, {"start": 12, "end": 13}], 10, 16)
        self.assertEqual(retained(10, 16, cuts), [(0, 2), (3, 4), (5, 6)])

    def test_overlapping_cuts_are_rejected(self):
        with self.assertRaises(PipelineError):
            intervals([{"start": 10, "end": 13}, {"start": 12, "end": 14}], 10, 15)

    def test_manual_frame_preserves_surrounding_automatic_layout(self):
        crop = ((0.4, 0.3),)
        shots = override_shots([Shot(0, 4, crop)],
                               [{"start": 11, "end": 12, "mode": "wide"}], 10, 4, ())
        self.assertEqual(shots, [Shot(0, 1, crop), Shot(1, 2, ()), Shot(2, 4, crop)])


class ReframeTests(unittest.TestCase):
    def test_wide_two_shot_keeps_both_faces(self):
        samples = [[(0.20, 0.23, 0.12), (0.83, 0.22, 0.13)]] * 6
        self.assertEqual(_layout(samples, 16 / 9, 9 / 16),
                         ((0.20, 0.23), (0.83, 0.22)))

    def test_without_faces_or_with_one_small_face_keeps_wide_frame(self):
        self.assertEqual(_layout([[], [], []], 16 / 9, 9 / 16), ())
        self.assertEqual(_layout([[(0.20, 0.23, 0.08)]] * 5, 16 / 9, 9 / 16), ())

    def test_close_subject_away_from_center_uses_face_anchor(self):
        self.assertEqual(_layout([[(0.75, 0.24, 0.22)]] * 4, 16 / 9, 9 / 16),
                         ((0.75, 0.24),))


class EditingTests(unittest.TestCase):
    def test_caption_position_changes_at_dialogue_layout_boundary(self):
        cfg = Config.load(ROOT / "config.studio.yaml")
        words = [dict(start=59.8, end=60.3, word="Фраза")]
        with tempfile.TemporaryDirectory() as folder:
            path = build_ass(words, cfg, Path(folder) / "caption.ass", stacked=[(60, 61)])
            events = [line for line in path.read_text(encoding="utf-8").splitlines()
                      if line.startswith("Dialogue:")]
        self.assertEqual(_ts(59.999), "0:01:00.00")
        self.assertIn("0:00:59.80,0:01:00.00", events[0])
        self.assertNotIn(r"\pos", events[0])
        self.assertIn("0:01:00.00,0:01:00.30", events[1])
        self.assertIn(r"\pos", events[1])

    def test_new_render_requires_review_again(self):
        with tempfile.TemporaryDirectory() as folder:
            state = State(Path(folder) / "state.db")
            state.add_video("source")
            state.add_clip(dict(id="clip", video_id="source", start=1.0, end=14.0))
            self.assertEqual(state.pending_clips(approved_only=True), [])
            state.set_clip_decision("clip", "approved")
            self.assertEqual(len(state.pending_clips(approved_only=True)), 1)
            state.save_clip_edit("clip", title="Версия 2", start=2, end=14, file="next.mp4",
                                 settings={"captions": "plain"})
            self.assertEqual(state.pending_clips(approved_only=True), [])
            self.assertEqual(state.reviewed_clips("source")[0]["decision"], "draft")

    def test_selection_prefers_a_question_to_a_context_dependent_reply(self):
        cfg = Config.load(ROOT / "config.studio.yaml")
        cfg.clip.count = 1
        cfg.clip.skip_first_seconds = cfg.clip.skip_last_seconds = 0
        cfg.clip.target_seconds, cfg.clip.min_seconds, cfg.clip.max_seconds = 10, 7, 13
        transcript = {"duration": 40, "segments": [
            {"start": 2, "end": 4, "text": "Ну да, это получается так."},
            {"start": 4.2, "end": 11.2, "text": "А потом мы обсуждали это ещё довольно долго."},
            {"start": 20, "end": 23, "text": "Когда вы впервые выступили перед зрителями?"},
            {"start": 23.3, "end": 30.1, "text": "На школьном концерте, и тогда я впервые понял, что люблю сцену."},
        ]}
        [selected] = select_heuristic(cfg, transcript)
        self.assertAlmostEqual(selected["start"], 20 - cfg.clip.pad_start)
