"""Состояние конвейера в SQLite: какие видео обработаны, какие клипы готовы."""
from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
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
CREATE TABLE IF NOT EXISTS deleted_clips (clip_id TEXT PRIMARY KEY REFERENCES clips(id));
CREATE TABLE IF NOT EXISTS clip_reviews (
    clip_id     TEXT PRIMARY KEY,
    decision    TEXT NOT NULL DEFAULT 'draft',
    settings    TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (clip_id) REFERENCES clips(id)
);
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
            c.execute("PRAGMA journal_mode=WAL")
            c.executescript(SCHEMA)

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.row_factory = sqlite3.Row
            with conn:
                yield conn
        finally:
            conn.close()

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

    def list_videos(self) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT v.*, (SELECT COUNT(*) FROM clips c WHERE c.video_id=v.id "
                "AND NOT EXISTS (SELECT 1 FROM deleted_clips d WHERE d.clip_id=c.id)) AS clip_count "
                "FROM videos v ORDER BY updated_at DESC, id"
            ).fetchall()
        return [dict(row) for row in rows]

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
            reason = clip.get("reason") or clip.get("hook")
            if reason:
                c.execute(
                    "INSERT INTO clip_reviews (clip_id, settings) VALUES (?,?) "
                    "ON CONFLICT(clip_id) DO NOTHING",
                    (clip["id"], json.dumps({"reason": reason}, ensure_ascii=False)),
                )

    def clips_for(self, video_id: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute("SELECT * FROM clips WHERE video_id=? ORDER BY id", (video_id,)).fetchall()
        return [dict(r) for r in rows]

    def reviewed_clips(self, video_id: str) -> list[dict]:
        with self._conn() as c:
            rows = c.execute(
                "SELECT c.*, COALESCE(r.decision, 'draft') AS decision, r.settings "
                "FROM clips c LEFT JOIN clip_reviews r ON r.clip_id=c.id "
                "WHERE c.video_id=? AND NOT EXISTS (SELECT 1 FROM deleted_clips d WHERE d.clip_id=c.id) "
                "ORDER BY c.id",
                (video_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def set_clip_deleted(self, video_id: str, clip_id: str, deleted: bool) -> bool:
        with self._lock, self._conn() as c:
            if not c.execute("SELECT 1 FROM clips WHERE id=? AND video_id=?", (clip_id, video_id)).fetchone():
                return False
            if deleted:
                c.execute("INSERT OR IGNORE INTO deleted_clips (clip_id) VALUES (?)", (clip_id,))
            else:
                c.execute("DELETE FROM deleted_clips WHERE clip_id=?", (clip_id,))
            return True

    def set_clip_decision(self, clip_id: str, decision: str) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "INSERT INTO clip_reviews (clip_id, decision) VALUES (?,?) "
                "ON CONFLICT(clip_id) DO UPDATE SET decision=excluded.decision",
                (clip_id, decision),
            )

    def save_clip_edit(self, clip_id: str, *, title: str, start: float, end: float,
                       file: str, settings: dict) -> None:
        with self._lock, self._conn() as c:
            c.execute(
                "UPDATE clips SET title=?, start_s=?, end_s=?, file=?, updated_at=? WHERE id=?",
                (title, start, end, file, _now(), clip_id),
            )
            c.execute(
                "INSERT INTO clip_reviews (clip_id, decision, settings) VALUES (?, 'draft', ?) "
                "ON CONFLICT(clip_id) DO UPDATE SET decision='draft', settings=excluded.settings",
                (clip_id, json.dumps(settings, ensure_ascii=False)),
            )

    def pending_clips(self, *, approved_only: bool = False) -> list[dict]:
        approval = " AND r.decision='approved'" if approved_only else ""
        with self._conn() as c:
            rows = c.execute(
                "SELECT c.*, v.url AS source_url, v.title AS source_title "
                "FROM clips c JOIN videos v ON v.id=c.video_id "
                "LEFT JOIN clip_reviews r ON r.clip_id=c.id WHERE c.uploaded=0 "
                "AND NOT EXISTS (SELECT 1 FROM deleted_clips d WHERE d.clip_id=c.id)"
                + approval + " ORDER BY c.created_at"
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
