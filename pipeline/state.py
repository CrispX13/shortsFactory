"""Состояние конвейера в SQLite: какие видео обработаны, какие клипы готовы."""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS videos (
    id          TEXT PRIMARY KEY,
    url         TEXT,
    title       TEXT,
    channel     TEXT,
    file        TEXT,
    duration    REAL,
    status      TEXT NOT NULL DEFAULT 'new',
    error       TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS clips (
    id          TEXT PRIMARY KEY,
    video_id    TEXT NOT NULL,
    file        TEXT,
    start_s     REAL,
    end_s       REAL,
    score       REAL,
    title       TEXT,
    description TEXT,
    tags        TEXT,
    uploaded    INTEGER NOT NULL DEFAULT 0,
    remote_url  TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL,
    FOREIGN KEY (video_id) REFERENCES videos(id)
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS idx_clips_video ON clips(video_id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.Lock()
        with self._conn() as c:
            c.executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    # ------------------------------------------------------------- видео
    def add_video(self, vid: str, *, url: str | None = None, title: str | None = None,
                  channel: str | None = None, file: str | None = None,
                  duration: float | None = None) -> str:
        now = _now()
        with self._lock, self._conn() as c:
            c.execute(
                """INSERT INTO videos (id, url, title, channel, file, duration, status, created_at, updated_at)
                   VALUES (?,?,?,?,?,?, 'new', ?, ?)
                   ON CONFLICT(id) DO UPDATE SET
                       url=COALESCE(excluded.url, videos.url),
                       title=COALESCE(excluded.title, videos.title),
                       channel=COALESCE(excluded.channel, videos.channel),
                       file=COALESCE(excluded.file, videos.file),
                       duration=COALESCE(excluded.duration, videos.duration),
                       updated_at=excluded.updated_at""",
                (vid, url, title, channel, file, duration, now, now),
            )
        return vid

    def get_video(self, vid: str) -> dict | None:
        with self._conn() as c:
            row = c.execute("SELECT * FROM videos WHERE id=?", (vid,)).fetchone()
        return dict(row) if row else None

    def set_status(self, vid: str, status: str, error: str | None = None) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE videos SET status=?, error=?, updated_at=? WHERE id=?",
                      (status, error, _now(), vid))

    def videos_with_status(self, *statuses: str) -> list[dict]:
        q = "SELECT * FROM videos WHERE status IN (%s) ORDER BY created_at" % ",".join("?" * len(statuses))
        with self._conn() as c:
            return [dict(r) for r in c.execute(q, statuses).fetchall()]

    def known_video_ids(self) -> set[str]:
        with self._conn() as c:
            return {r["id"] for r in c.execute("SELECT id FROM videos").fetchall()}

    # ------------------------------------------------------------- клипы
    def add_clip(self, clip: dict) -> None:
        now = _now()
        with self._lock, self._conn() as c:
            c.execute(
                """INSERT INTO clips (id, video_id, file, start_s, end_s, score, title,
                                      description, tags, uploaded, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET
                       file=excluded.file, start_s=excluded.start_s, end_s=excluded.end_s,
                       score=excluded.score, title=excluded.title,
                       description=excluded.description, tags=excluded.tags,
                       updated_at=excluded.updated_at""",
                (clip["id"], clip["video_id"], clip.get("file"), clip.get("start"),
                 clip.get("end"), clip.get("score"), clip.get("title"),
                 clip.get("description"), json.dumps(clip.get("tags") or [], ensure_ascii=False),
                 1 if clip.get("uploaded") else 0, now, now),
            )

    def clips_for(self, video_id: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM clips WHERE video_id=? ORDER BY id", (video_id,)).fetchall()
        return [dict(r) for r in rows]

    def pending_clips(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT c.*, v.url AS source_url, v.title AS source_title "
                "FROM clips c JOIN videos v ON v.id=c.video_id WHERE c.uploaded=0 ORDER BY c.created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def mark_uploaded(self, clip_id: str, remote_url: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("UPDATE clips SET uploaded=1, remote_url=?, updated_at=? WHERE id=?",
                      (remote_url, _now(), clip_id))

    # ------------------------------------------------------------- прочее
    def kv_get(self, key: str, default: str | None = None) -> str | None:
        with self._conn() as c:
            row = c.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return row["v"] if row else default

    def kv_set(self, key: str, value: str) -> None:
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO kv (k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                      (key, value))

    def stats(self) -> dict:
        with self._conn() as c:
            v = c.execute("SELECT COUNT(*) n FROM videos").fetchone()["n"]
            cl = c.execute("SELECT COUNT(*) n FROM clips").fetchone()["n"]
            up = c.execute("SELECT COUNT(*) n FROM clips WHERE uploaded=1").fetchone()["n"]
        return {"videos": v, "clips": cl, "uploaded": up}
