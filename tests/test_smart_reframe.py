"""Behavior checks including a real FFmpeg render with controlled model decisions."""
import json
import math
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from pipeline.ai import api_key, request_json
from pipeline.config import Config
from pipeline.reframe import parse_frames, crop_expressions, plan_crop
from pipeline.render import render_clip
from pipeline.select import _transcript_batches, _validate_llm_clips, select_llm, select_clips
from pipeline.settings_ui import update_yaml_settings
from pipeline.subtitles import build_ass
from pipeline.utils import PipelineError, Tools, ffprobe_info, run

ROOT = Path(__file__).resolve().parents[1]


def config():
    return Config.load(ROOT / "config.example.yaml")


class DecisionTests(unittest.TestCase):
    def test_malformed_json_retries_once_without_exposing_request(self):
        cfg = config()
        def response(text):
            return SimpleNamespace(choices=[SimpleNamespace(finish_reason="stop", message=SimpleNamespace(content=text))], usage=None)
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-secret"}), patch("openai.OpenAI") as factory:
            create = factory.return_value.__enter__.return_value.chat.completions.create
            create.side_effect = [response("invalid"), response('{"ok":true}')]
            self.assertTrue(request_json(cfg.root, cfg.select, [])['ok'])
            self.assertEqual(create.call_count, 2)
            create.side_effect = [response("invalid"), response("still invalid")]
            with self.assertRaises(PipelineError):
                request_json(cfg.root, cfg.select, [])

    def test_invalid_boxes_and_uncertain_speakers_preserve_full_frame(self):
        cfg = config()
        for box, confidence in [([0, 0, 1, 1], .99), ([float('nan'), 0, .2, .8], .99),
                                ([-.1, 0, .2, .8], .99), ([.1, .1, .2, .8], .1)]:
            rows = {"frames": [{"index": 0, "mode": "crop", "bbox": box, "confidence": confidence}]}
            self.assertEqual(parse_frames(rows, [0], {0: 0}, cfg, 16/9)[0]["mode"], "wide")

    def test_missing_or_duplicate_indices_fail_instead_of_guessing(self):
        cfg = config()
        with self.assertRaises(PipelineError):
            parse_frames({"frames": []}, [0], {0: 0}, cfg, 16/9)
        with self.assertRaises(PipelineError):
            parse_frames({"frames": [{"index": 0}, {"index": 0}]}, [0], {0: 0}, cfg, 16/9)

    def test_llm_rejects_out_of_bounds_and_nonfinite_times(self):
        cfg = config()
        rows = [{"start": 10, "end": 40}, {"start": -1, "end": 30},
                {"start": 20, "end": 21}, {"start": 0, "end": 1000},
                {"start": float('nan'), "end": 30}]
        clips = _validate_llm_clips(cfg, {"clips": rows}, 100)
        self.assertEqual(len(clips), 1)
        self.assertEqual(clips[0]["start"], 10)

    def test_api_failure_does_not_silently_enable_heuristics(self):
        cfg = config()
        with patch("pipeline.select.select_llm", side_effect=PipelineError("API failed")):
            with self.assertRaises(PipelineError):
                select_clips(cfg, {})

    def test_overlapping_candidates_from_llm_are_filtered(self):
        cfg = config()
        transcript = {"duration": 100, "segments": [
            {"start": i, "end": i+1, "text": "word", "words": []} for i in range(100)]}
        response = {"clips": [{"start": 10, "end": 40, "score": 95},
                               {"start": 20, "end": 50, "score": 90},
                               {"start": 60, "end": 90, "score": 80}]}
        with patch("pipeline.select.request_json", return_value=response):
            self.assertEqual([c["start"] for c in select_llm(cfg, transcript)], [10, 60])

    def test_long_transcript_includes_middle_and_end(self):
        transcript = {"segments": [{"start": i*5, "end": i*5+4, "text": f"MARKER{i} " + "word "*30,
                                     "words": []} for i in range(300)]}
        batches = _transcript_batches(transcript, 55, max_chars=2000)
        text = "\n".join(batches)
        self.assertGreater(len(batches), 1)
        for i in range(300):
            self.assertIn(f"MARKER{i} ", text)

    def test_credentials_prefer_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg = config()
            cfg.select.api_key_file = "key.txt"
            Path(temp, "key.txt").write_text("file-value\n", encoding="utf-8")
            with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "env-value"}):
                self.assertEqual(api_key(Path(temp), cfg.select), "env-value")

    def test_banner_settings_toggle_and_ass_generation(self):
        with tempfile.TemporaryDirectory() as temp:
            cfg_path = Path(temp) / "config.yaml"
            cfg_path.write_text((ROOT / "config.example.yaml").read_text(encoding="utf-8"), encoding="utf-8")
            update_yaml_settings(cfg_path, {"banner": {"enabled": True, "duration": 7.0, "font_size": 94}})
            loaded = Config.load(cfg_path)
            self.assertTrue(loaded.banner.enabled)
            self.assertEqual(loaded.banner.duration, 7.0)
            self.assertEqual(loaded.banner.font_size, 94)

            ass_file = Path(temp) / "test.ass"
            words = [{"start": 10.0, "end": 11.0, "word": "Привет"},
                     {"start": 11.0, "end": 12.0, "word": "мир"}]
            build_ass(words, loaded, ass_file, clip_start=10.0, clip_duration=25.0,
                      banner_text="Илон Маск объясняет, почему ракета взорвалась на старте")
            content = ass_file.read_text(encoding="utf-8")
            self.assertIn("Style: Banner,Arial Black,94,", content)
            self.assertIn("Dialogue: 1,0:00:00.00,0:00:07.00,Banner,", content)
            self.assertIn(r"\N", content)

    def test_llm_extracts_banner_or_falls_back_to_title(self):
        cfg = config()
        rows = [
            {"start": 10, "end": 40, "title": "Заголовок 1", "banner": "Кто и зачем создал этот проект", "score": 90},
            {"start": 50, "end": 80, "title": "Заголовок 2", "score": 80},
        ]
        clips = _validate_llm_clips(cfg, {"clips": rows}, 100)
        self.assertEqual(len(clips), 2)
        self.assertEqual(clips[0]["banner"], "Кто и зачем создал этот проект")
        self.assertEqual(clips[1]["banner"], "Заголовок 2")


class RenderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cfg = config()
        cls.tools = Tools.discover(cfg.tools_dir)

    def test_real_render_switches_subjects_and_retains_uncertain_wide_shot(self):
        with tempfile.TemporaryDirectory(prefix="shorts-test-") as temp:
            cfg = config()
            cfg.root = Path(temp)
            cfg.render.width, cfg.render.height, cfg.render.fps = 180, 320, 10
            cfg.render.encoder = "x264"
            cfg.vision.batch_size = 3  # Force batch boundaries and context image.
            source = Path(temp)/"source.mp4"
            run([self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=gray:s=640x360:r=10:d=8,drawbox=x=64:y=40:w=116:h=270:color=red:t=fill,drawbox=x=460:y=40:w=116:h=270:color=blue:t=fill",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=8", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)])
            calls = []

            def model(root, settings, messages, **kw):
                import re
                content = messages[1]["content"]
                calls.append(content)
                rows = []
                for block in content:
                    m = re.match(r"Frame index=(\d+)", block.get("text", ""))
                    if not m:
                        continue
                    i = int(m[1])
                    wide = i in (2, 3)
                    left = i < 2
                    rows.append({"index": i, "mode": "wide" if wide else "crop",
                                 "bbox": None if wide else ([.1, .12, .28, .86] if left else [.72, .12, .9, .86]),
                                 "confidence": .95, "subject_id": "left" if left else "right", "cut": i == 4})
                return {"frames": rows}

            transcript = {"segments": [{"start": 1, "end": 7, "text": "A test interview"}]}
            output = Path(temp)/"result.mp4"
            with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "test-key"}), patch("pipeline.reframe.request_json", side_effect=model):
                render_clip(cfg, self.tools, source, 1, 7, output, transcript=transcript)
                # Repeated planning must not spend another API request.
                plan_crop(cfg, self.tools, source, 1, 7, transcript=transcript, aspect=16/9)
            self.assertEqual(len(calls), 2)
            self.assertIn("A test interview", calls[0][0]["text"])
            info = ffprobe_info(self.tools.ffprobe, output)
            video = next(s for s in info["streams"] if s["codec_type"] == "video")
            self.assertEqual((video["width"], video["height"]), (180, 320))
            self.assertTrue(any(s["codec_type"] == "audio" for s in info["streams"]))
            self.assertAlmostEqual(float(info["format"]["duration"]), 6, delta=.2)
            for time, expected in [(0.5, "red"), (2.5, "gray"), (4.5, "blue")]:
                pixels = subprocess.check_output([self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", str(time), "-i", str(output), "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
                offset = (160*180+90)*3
                r, g, b = pixels[offset:offset+3]
                if expected == "red":
                    self.assertGreater(r, b+80)
                elif expected == "blue":
                    self.assertGreater(b, r+80)
                else:
                    self.assertLess(abs(r-b), 20)
            self.assertTrue(output.with_suffix(".reframe.json").is_file())

    def test_maximum_frame_count_expression_runs_in_ffmpeg(self):
        cfg = config()
        cfg.render.width, cfg.render.height = 90, 160
        points = [{"time": i*.1, "mode": "crop", "cx": .2 if i%2 else .8,
                   "cy": .5, "subject_id": "speaker", "cut": False} for i in range(120)]
        from pipeline.render import _filter_graph
        graph = _filter_graph(cfg, None, {"points": points, "duration": 12})
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp)/"graph.txt"
            script.write_text(graph, encoding="utf-8")
            run([self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=red:s=320x180:r=2:d=12", "-filter_complex_script", str(script), "-map", "[v0]", "-f", "null", "-"])

    def test_top_banner_renders_and_disappears_after_duration(self):
        with tempfile.TemporaryDirectory(prefix="shorts-banner-test-") as temp:
            cfg = config()
            cfg.root = Path(temp)
            cfg.render.width, cfg.render.height, cfg.render.fps = 360, 640, 10
            cfg.render.reframe = "crop"
            cfg.render.encoder = "x264"
            cfg.subtitles.enabled = False
            cfg.banner.enabled = True
            cfg.banner.duration = 2.0
            cfg.banner.font_size = 64
            cfg.banner.margin_v = 60

            source = Path(temp) / "source.mp4"
            run([self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
                 "color=black:s=360x640:r=10:d=5",
                 "-f", "lavfi", "-i", "sine=frequency=440:duration=5",
                 "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(source)])
            output = Path(temp) / "banner.mp4"
            render_clip(cfg, self.tools, source, 0, 4.5, output,
                        banner_text="КОНТЕКСТ РАЗГОВОРА СВЕРХУ")

            # В 0.8 с (до истечения 2.0 с) в верхней части кадра должны быть светлые пиксели текста.
            early = subprocess.check_output([
                self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", "0.8",
                "-i", str(output), "-frames:v", "1", "-vf", "crop=320:140:20:30",
                "-f", "rawvideo", "-pix_fmt", "gray", "-"
            ])
            # В 3.2 с (после истечения 2.0 с) верхняя часть кадра снова полностью чёрная.
            late = subprocess.check_output([
                self.tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-ss", "3.2",
                "-i", str(output), "-frames:v", "1", "-vf", "crop=320:140:20:30",
                "-f", "rawvideo", "-pix_fmt", "gray", "-"
            ])
            self.assertGreater(max(early), 180)
            self.assertLess(max(late), 25)


if __name__ == "__main__":
    unittest.main()
