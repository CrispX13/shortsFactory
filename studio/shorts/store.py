from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from contextlib import contextmanager

from .config import DATA


class Store:
    def __init__(self, path: Path = DATA / "jobs.sqlite3"):
        self.path = path
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("""CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, fingerprint TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
                name TEXT NOT NULL, options TEXT NOT NULL, status TEXT NOT NULL,
                stage TEXT NOT NULL, progress REAL NOT NULL, message TEXT NOT NULL,
                created REAL NOT NULL, updated REAL NOT NULL, error TEXT,
                result TEXT, cancel INTEGER NOT NULL DEFAULT 0)""")
            db.execute("""CREATE TABLE IF NOT EXISTS channels (
                id TEXT PRIMARY KEY,
                url TEXT NOT NULL,
                name TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_checked REAL,
                last_video_id TEXT,
                last_video_title TEXT,
                last_error TEXT,
                created REAL NOT NULL
            )""")
            db.execute("""CREATE TABLE IF NOT EXISTS seen_videos (
                video_id TEXT PRIMARY KEY,
                channel_id TEXT NOT NULL,
                title TEXT,
                url TEXT,
                published TEXT,
                job_id TEXT,
                status TEXT NOT NULL,
                created REAL NOT NULL
            )""")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.row_factory = sqlite3.Row
            with db:
                yield db
        finally:
            db.close()

    def import_completed(self, video: dict, result: dict, options: dict):
        fingerprint = "editor:" + video["id"]
        job_id = uuid.uuid5(uuid.NAMESPACE_URL, fingerprint).hex
        now = time.time()
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (job_id, fingerprint, video["file"], video["title"] or video["id"],
                 json.dumps(options), "done", "done", 100, "Клипы из редактора", now, now,
                 None, json.dumps(result, ensure_ascii=False), 0))
        return job_id

    def enqueue(self, source: Path, options: dict, name: str | None = None):
        stat = source.stat()
        fingerprint = f"{source.resolve()}|{stat.st_size}|{stat.st_mtime_ns}"
        with self.connect() as db:
            found = db.execute("SELECT id FROM jobs WHERE fingerprint=?", (fingerprint,)).fetchone()
            if found:
                return found["id"]
            job_id = uuid.uuid4().hex
            now = time.time()
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                job_id, fingerprint, str(source.resolve()), name or source.name,
                json.dumps(options, ensure_ascii=False), "queued", "queued", 0,
                "Ожидает обработки", now, now, None, None, 0))
            return job_id

    def enqueue_url(self, url: str, options: dict, name: str | None = None, video_id: str | None = None):
        fingerprint = f"yt:{video_id}" if video_id else f"url:{url.strip()}"
        with self.connect() as db:
            found = db.execute("SELECT id FROM jobs WHERE fingerprint=?", (fingerprint,)).fetchone()
            if found:
                return found["id"]
            job_id = uuid.uuid4().hex
            now = time.time()
            db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
                job_id, fingerprint, url.strip(), name or url.strip(),
                json.dumps(options, ensure_ascii=False), "queued", "queued", 0,
                "В очереди на скачивание с YouTube", now, now, None, None, 0))
            return job_id

    @staticmethod
    def decode(row):
        if row is None:
            return None
        result = dict(row)
        for key in ("options", "result"):
            result[key] = json.loads(result[key]) if result[key] else None
        return result

    def get(self, job_id):
        with self.connect() as db:
            return self.decode(db.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone())

    def list(self):
        with self.connect() as db:
            return [self.decode(row) for row in db.execute("SELECT * FROM jobs ORDER BY created DESC")]

    def next_job(self):
        with self.connect() as db:
            return self.decode(db.execute("SELECT * FROM jobs WHERE status='queued' ORDER BY created LIMIT 1").fetchone())

    def update(self, job_id, **values):
        allowed = {"status", "stage", "progress", "message", "error", "result", "cancel", "source", "name"}
        assert values.keys() <= allowed
        if "result" in values:
            values["result"] = json.dumps(values["result"], ensure_ascii=False)
        values["updated"] = time.time()
        with self.connect() as db:
            fields = ",".join(f"{key}=?" for key in values)
            db.execute(f"UPDATE jobs SET {fields} WHERE id=?", (*values.values(), job_id))

    def recover(self):
        with self.connect() as db:
            db.execute("UPDATE jobs SET status='queued',cancel=0,message='Продолжаем после перезапуска' WHERE status='running'")

    def cancelled(self, job_id):
        return bool(self.get(job_id)["cancel"])

    # ------------------------------------------------------------ каналы YouTube
    def list_channels(self) -> list[dict]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM channels ORDER BY created DESC").fetchall()
            out = []
            for r in rows:
                item = dict(r)
                item["enabled"] = bool(item["enabled"])
                cnt = db.execute(
                    "SELECT COUNT(*) AS n FROM seen_videos WHERE channel_id=? AND status='queued'",
                    (item["id"],),
                ).fetchone()
                item["queued_count"] = cnt["n"] if cnt else 0
                out.append(item)
            return out

    def get_channel(self, channel_id: str) -> dict | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM channels WHERE id=?", (channel_id,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["enabled"] = bool(item["enabled"])
            return item

    def upsert_channel(self, channel_id: str, url: str, name: str, enabled: bool = True) -> tuple[dict, bool]:
        """Добавить или обновить канал. Возвращает (запись, is_new)."""
        now = time.time()
        with self.connect() as db:
            existing = db.execute("SELECT id FROM channels WHERE id=?", (channel_id,)).fetchone()
            is_new = existing is None
            if is_new:
                db.execute(
                    "INSERT INTO channels (id, url, name, enabled, last_checked, last_video_id, last_video_title, last_error, created) "
                    "VALUES (?,?,?,?,NULL,NULL,NULL,NULL,?)",
                    (channel_id, url, name, 1 if enabled else 0, now),
                )
            else:
                db.execute(
                    "UPDATE channels SET url=?, name=?, enabled=? WHERE id=?",
                    (url, name, 1 if enabled else 0, channel_id),
                )
        return self.get_channel(channel_id), is_new

    def set_channel_enabled(self, channel_id: str, enabled: bool) -> dict | None:
        with self.connect() as db:
            db.execute("UPDATE channels SET enabled=? WHERE id=?", (1 if enabled else 0, channel_id))
        return self.get_channel(channel_id)

    def delete_channel(self, channel_id: str) -> bool:
        with self.connect() as db:
            cur = db.execute("DELETE FROM channels WHERE id=?", (channel_id,))
            db.execute("DELETE FROM seen_videos WHERE channel_id=?", (channel_id,))
            return cur.rowcount > 0

    def update_channel_check(
        self,
        channel_id: str,
        *,
        name: str | None = None,
        last_video_id: str | None = None,
        last_video_title: str | None = None,
        last_error: str | None = None,
    ) -> None:
        now = time.time()
        with self.connect() as db:
            if name:
                db.execute(
                    "UPDATE channels SET name=?, last_checked=?, "
                    "last_video_id=COALESCE(?, last_video_id), "
                    "last_video_title=COALESCE(?, last_video_title), "
                    "last_error=? WHERE id=?",
                    (name, now, last_video_id, last_video_title, last_error, channel_id),
                )
            else:
                db.execute(
                    "UPDATE channels SET last_checked=?, "
                    "last_video_id=COALESCE(?, last_video_id), "
                    "last_video_title=COALESCE(?, last_video_title), "
                    "last_error=? WHERE id=?",
                    (now, last_video_id, last_video_title, last_error, channel_id),
                )

    def is_video_seen(self, video_id: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT 1 FROM seen_videos WHERE video_id=?", (video_id,)).fetchone()
            return row is not None

    def mark_video_seen(
        self,
        video_id: str,
        channel_id: str,
        *,
        title: str = "",
        url: str = "",
        published: str = "",
        status: str = "queued",
        job_id: str | None = None,
    ) -> None:
        now = time.time()
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO seen_videos (video_id, channel_id, title, url, published, job_id, status, created) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (video_id, channel_id, title, url, published, job_id, status, now),
            )
