import importlib
import json

import pytest
from fastapi.testclient import TestClient

from shorts.store import Store


@pytest.fixture
def client(tmp_path, monkeypatch):
    app_module = importlib.import_module("shorts.app")
    inbox = tmp_path / "incoming"
    inbox.mkdir()
    monkeypatch.setattr(app_module, "INCOMING", inbox)
    monkeypatch.setattr(app_module, "store", Store(tmp_path / "jobs.sqlite3"))
    # No lifespan here: API tests must not run the processing worker.
    return TestClient(app_module.app, base_url="http://127.0.0.1")


def test_upload_streams_and_does_not_expose_secret_or_local_source(client):
    result = client.post("/api/jobs", files={"file": ("../../интервью.mp4", b"fake-content", "video/mp4")},
                         data={"options": json.dumps({"context": "Тест", "max_clips": 6})})
    assert result.status_code == 200
    job = client.get("/api/jobs/" + result.json()["id"]).json()
    assert job["name"] == "интервью.mp4"
    assert job["options"]["context"] == "Тест"
    assert "source" not in job and "api_key" not in job["options"]
    assert client.get("/api/jobs/" + job["id"] + "/files/settings.json").status_code == 404
    assert client.post("/api/jobs/" + job["id"] + "/cancel").status_code == 200
    assert client.get("/api/jobs/" + job["id"]).json()["status"] == "cancelled"
    assert client.post("/api/jobs/" + job["id"] + "/retry").status_code == 200


def test_bad_uploads_and_cross_origin_requests_are_rejected(client):
    assert client.post("/api/jobs", files={"file": ("x.exe", b"abc")}).status_code == 400
    assert client.post("/api/jobs", files={"file": ("x.mp4", b"")}).status_code == 400
    assert client.post("/api/jobs", files={"file": ("x.mp4", b"abc")}, data={"options": "[]"}).status_code == 422
    assert client.put("/api/settings", json={"model": "bad"}, headers={"Origin": "https://example.com"}).status_code == 403
    assert client.get("/api/settings", headers={"Host": "attacker.example"}).status_code == 400
    assert "api_key" not in client.get("/api/settings").json()


def test_upload_accepts_hero_layout_and_advertises_support(client):
    assert "smart" in client.get("/api/settings").json()["supported_layouts"]
    response = client.post("/api/jobs", files={"file": ("interview.mp4", b"video")},
                           data={"options": json.dumps({"layout": "smart", "context_banner": True, "banner_seconds": 7})})
    assert response.status_code == 200
    job = client.get("/api/jobs/" + response.json()["id"]).json()
    assert job["options"]["layout"] == "smart"
    assert job["options"]["context_banner"] is True
    assert job["options"]["banner_seconds"] == 7
