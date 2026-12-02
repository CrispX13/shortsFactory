import json
import time

from editor.config import Config
from shorts import editor_api
from shorts.config import Settings
from shorts.store import Store


def test_pipeline_result_and_editor_share_edits_deletion_and_upload(tmp_path, monkeypatch):
    config_file = tmp_path / "config.yaml"
    config_file.write_text("{}", "utf-8")
    results = tmp_path / "results"
    results.mkdir()
    monkeypatch.setattr(editor_api, "RESULTS", results)
    shared = editor_api.SharedEditor(Config.load(config_file))
    store = Store(tmp_path / "jobs.sqlite3")
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    job_id = store.enqueue(source, Settings().model_dump(exclude={"api_key"}))
    out = results / job_id
    out.mkdir()
    (out / "clip_01.mp4").write_bytes(b"original")
    (out / "transcript.json").write_text(json.dumps({
        "duration": 40, "segments": [{"start": 2, "end": 4,
            "words": [{"start": 2, "end": 4, "text": "Реплика"}]}]}), "utf-8")
    result = {"source_duration": 40, "layout": "smart", "context_banner": True,
              "clips": [{"file": "clip_01.mp4", "title": "Первая версия", "banner": "Контекст",
                         "start": 1, "end": 32, "duration": 31}]}
    store.update(job_id, status="done", result=result)
    shared.sync(store)
    job = store.get(job_id)
    [original] = shared.public_job(job)["result"]["clips"]
    video_id, clip_id = original["editor_video"], original["editor_clip"]
    project = shared.studio.project(video_id)
    assert project["words"][0]["word"] == "Реплика"
    assert shared.studio.media(video_id, clip_id).read_bytes() == b"original"
    shared.studio.delete_clip(video_id, clip_id)
    shared.sync(store)
    assert shared.public_job(job)["result"]["clips"] == []
    shared.studio.delete_clip(video_id, clip_id, restore=True)

    def render(cfg, tools, source, start, end, target, **kwargs):
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"edited")

    monkeypatch.setattr("editor.studio.render.render_clip", render)
    shared.studio.edit(dict(video=video_id, clip=clip_id, version=project["version"],
                           start=1, end=32, title="После монтажа", reframe="smart",
                           captions="karaoke", cuts=[{"start": 5, "end": 7}], banner="Правка"))
    for _ in range(100):
        if not shared.studio.library()["job"]["running"]:
            break
        time.sleep(0.01)
    assert shared.studio.library()["job"]["error"] is None
    shared.sync(store)
    [edited] = shared.public_job(job)["result"]["clips"]
    assert edited["duration"] == 29
    assert edited["title"] == "После монтажа"
    assert edited["banner"] == "Правка"
    assert shared.studio.media(video_id, clip_id).read_bytes() == b"edited"
    seen = []

    def upload(path, **kwargs):
        seen.append((path.read_bytes(), kwargs["title"]))
        return {"url": "https://youtube.com/shorts/test", "video_id": "test", "privacy": "private"}

    monkeypatch.setattr(editor_api.youtube_upload, "upload_clip", upload)
    assert shared.upload(video_id, clip_id)["video_id"] == "test"
    assert shared.upload(video_id, clip_id)["already_uploaded"]
    assert seen == [(b"edited", "После монтажа")]


def test_legacy_library_import_is_idempotent_and_preserves_deleted_clips(tmp_path):
    config = tmp_path / "config.yaml"
    config.write_text("{}", "utf-8")
    shared = editor_api.SharedEditor(Config.load(config))
    state = shared.state
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    movie = shared.studio.cfg.outbox / "clip.mp4"
    movie.write_bytes(b"clip")
    state.add_video("legacy", title="Старый выпуск", file=str(source), duration=40)
    state.set_status("legacy", "done")
    state.add_clip(dict(id="legacy_c01", video_id="legacy", file=str(movie), start=0, end=31))
    state.set_clip_deleted("legacy", "legacy_c01", True)
    store = Store(tmp_path / "jobs.sqlite3")
    shared.import_legacy(store)
    shared.import_legacy(store)
    [job] = store.list()
    shared.sync(store)
    assert shared.public_job(job)["result"]["clips"] == []
    state.set_clip_deleted("legacy", "legacy_c01", False)
    [restored] = shared.public_job(job)["result"]["clips"]
    assert restored["editor_video"] == "legacy"
    assert restored["editor_clip"] == "legacy_c01"
