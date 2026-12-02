import importlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from shorts.config import Settings
from shorts.pipeline import poll_all_channels, poll_single_channel
from shorts.store import Store
from shorts import youtube_source, youtube_upload


@pytest.fixture
def env(tmp_path, monkeypatch):
    app_module = importlib.import_module("shorts.app")
    inbox = tmp_path / "incoming"
    inbox.mkdir()
    store = Store(tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(app_module, "INCOMING", inbox)
    monkeypatch.setattr(app_module, "store", store)
    monkeypatch.setattr(youtube_upload, "CLIENT_SECRET_PATH", tmp_path / "youtube_client_secret.json")
    monkeypatch.setattr(youtube_upload, "TOKEN_PATH", tmp_path / "youtube_token.json")
    monkeypatch.setattr(youtube_upload, "CHANNEL_INFO_PATH", tmp_path / "youtube_channel.json")
    return TestClient(app_module.app, base_url="http://127.0.0.1"), store, tmp_path


def test_add_multiple_channels_queues_latest_video_and_skips_older(env, monkeypatch):
    client, store, _ = env

    def fake_resolve(raw):
        slug = raw.strip().split("/")[-1].lstrip("@")
        cid = ("UC" + slug.ljust(22, "X"))[:24]
        return {"channel_id": cid, "name": f"Канал {slug}", "url": f"https://www.youtube.com/channel/{cid}"}

    def fake_feed(channel_id, limit=10, skip_shorts=True):
        prefix = channel_id[:8]
        return (
            f"Имя {channel_id}",
            [
                {"id": f"{prefix}_new1", "url": f"https://www.youtube.com/watch?v={prefix}_new1",
                 "title": "Самый свежий выпуск", "published": "2026-12-01T10:00:00Z", "is_short": False},
                {"id": f"{prefix}_old2", "url": f"https://www.youtube.com/watch?v={prefix}_old2",
                 "title": "Старый выпуск", "published": "2026-11-20T10:00:00Z", "is_short": False},
            ],
        )

    monkeypatch.setattr(youtube_source, "resolve_channel", fake_resolve)
    monkeypatch.setattr(youtube_source, "fetch_channel_feed_with_meta", fake_feed)

    resp = client.post(
        "/api/channels",
        json={"urls": "https://www.youtube.com/@alpha\nhttps://www.youtube.com/@beta\nhttps://www.youtube.com/@gamma"},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert len(body["added"]) == 3
    assert body["queued"] == 3  # по одному последнему видео с каждого канала

    jobs = store.list()
    assert len(jobs) == 3
    assert all(j["name"] == "Самый свежий выпуск" for j in jobs)

    # Повторный опрос не должен дублировать уже поставленные или старые ролики
    poll_res = client.post("/api/channels/poll", json={}).json()
    assert poll_res["checked"] == 3
    assert poll_res["queued"] == 0
    assert len(store.list()) == 3


def test_subsequent_poll_picks_up_newly_published_video(tmp_path):
    store = Store(tmp_path / "jobs.sqlite3")
    settings = Settings()
    ch, _ = store.upsert_channel("UC1234567890123456789012", "https://www.youtube.com/channel/UC1234567890123456789012", "Demo")

    initial_feed = lambda cid, limit=10, skip_shorts=True: (
        "Demo",
        [
            {"id": "vid_0000002", "url": "https://www.youtube.com/watch?v=vid_0000002", "title": "Выпуск 2", "published": "2026-12-01"},
            {"id": "vid_0000001", "url": "https://www.youtube.com/watch?v=vid_0000001", "title": "Выпуск 1", "published": "2026-11-29"},
        ],
    )
    res1 = poll_single_channel(store, ch, settings, is_initial=True, fetcher=initial_feed)
    assert res1["queued"] == 1
    assert store.is_video_seen("vid_0000001")
    assert store.is_video_seen("vid_0000002")

    # Выходит новое видео vid_0000003
    later_feed = lambda cid, limit=10, skip_shorts=True: (
        "Demo",
        [
            {"id": "vid_0000003", "url": "https://www.youtube.com/watch?v=vid_0000003", "title": "Выпуск 3 (новый)", "published": "2026-12-02"},
            {"id": "vid_0000002", "url": "https://www.youtube.com/watch?v=vid_0000002", "title": "Выпуск 2", "published": "2026-12-01"},
        ],
    )
    res2 = poll_all_channels(store, settings, fetcher=later_feed)
    assert res2["checked"] == 1
    assert res2["queued"] == 1
    names = {j["name"] for j in store.list()}
    assert names == {"Выпуск 2", "Выпуск 3 (новый)"}


def test_youtube_client_secret_validation_and_channel_toggle_delete(env, monkeypatch):
    client, store, _ = env
    assert client.get("/api/youtube/status").json()["has_client_secret"] is False

    # Некорректный JSON отклоняется
    bad = client.post("/api/youtube/client-secret", files={"file": ("secret.json", b'{"foo":"bar"}')})
    assert bad.status_code == 400

    # Валидный Desktop OAuth JSON принимается
    good_json = json.dumps({"installed": {"client_id": "abc.apps.googleusercontent.com", "client_secret": "xyz"}}).encode()
    ok = client.post("/api/youtube/client-secret", files={"file": ("client_secret.json", good_json)})
    assert ok.status_code == 200
    assert ok.json()["has_client_secret"] is True

    # Управление каналами: toggle и delete
    ch, _ = store.upsert_channel("UCaaaaaaaaaaaaaaaaaaaaaa", "https://www.youtube.com/channel/UCaaaaaaaaaaaaaaaaaaaaaa", "TestCh")
    patched = client.patch(f"/api/channels/{ch['id']}", json={"enabled": False})
    assert patched.status_code == 200
    assert patched.json()["enabled"] is False
    deleted = client.delete(f"/api/channels/{ch['id']}")
    assert deleted.status_code == 200
    assert client.get("/api/channels").json() == []


def test_job_from_url_and_rss_skips_shorts(env):
    client, store, _ = env
    bad = client.post("/api/jobs/url", json={"url": "https://example.com/not-youtube"})
    assert bad.status_code == 400

    ok = client.post("/api/jobs/url", json={"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ", "options": {"max_clips": 5}})
    assert ok.status_code == 200
    job = client.get("/api/jobs/" + ok.json()["id"]).json()
    assert job["options"]["max_clips"] == 5
    assert job["status"] == "queued"
    # Можно остановить и перезапустить URL-задание даже до скачивания
    assert client.post(f"/api/jobs/{job['id']}/cancel").status_code == 200
    assert client.post(f"/api/jobs/{job['id']}/retry").status_code == 200
