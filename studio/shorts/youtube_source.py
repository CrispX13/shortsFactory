"""Мониторинг YouTube-каналов (RSS) и скачивание видео через yt-dlp."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from .config import DATA
from .media import Cancelled, ffmpeg

logger = logging.getLogger(__name__)

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

YT_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

_CHANNEL_ID_RE = re.compile(r'"(?:channelId|externalId|browseId)":"(UC[\w-]{22})"')
_OG_TITLE_RE = re.compile(r'<meta\s+property="og:title"\s+content="([^"]+)"', re.IGNORECASE)
_PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")
_VIDEO_ID_RE = re.compile(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([\w-]{11})")


def _http_get(url: str, timeout: int = 25) -> str:
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept-Language": "ru,en;q=0.9",
            "Cookie": "CONSENT=YES+cb.20240101-01-p0.en+FX+100",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def extract_video_id(url: str) -> str | None:
    m = _VIDEO_ID_RE.search(url or "")
    return m.group(1) if m else None


def normalize_channel_url(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        raise ValueError("Пустая ссылка на канал")
    if re.fullmatch(r"UC[\w-]{22}", text):
        return f"https://www.youtube.com/channel/{text}"
    if text.startswith("@"):
        return f"https://www.youtube.com/{text}"
    if not text.startswith(("http://", "https://")):
        if "youtube.com" in text or "youtu.be" in text:
            return "https://" + text.lstrip("/")
        return f"https://www.youtube.com/@{text.lstrip('@/')}"
    return text


def resolve_channel(raw: str) -> dict:
    """Определить channel_id (UC...) и название YouTube-канала по ссылке или @handle."""
    url = normalize_channel_url(raw)
    channel_id = None
    name = ""

    m_direct = re.search(r"/channel/(UC[\w-]{22})", url)
    if m_direct:
        channel_id = m_direct.group(1)

    if not channel_id:
        try:
            html = _http_get(url)
            m_id = _CHANNEL_ID_RE.search(html)
            if m_id:
                channel_id = m_id.group(1)
            m_title = _OG_TITLE_RE.search(html)
            if m_title:
                name = m_title.group(1).strip()
        except Exception as exc:
            logger.debug("HTML resolve failed for %s: %s", url, exc)

    if not channel_id:
        # Фолбэк через yt-dlp
        cmd = [
            sys.executable, "-m", "yt_dlp",
            "--flat-playlist", "--playlist-items", "1",
            "--dump-single-json", "--no-warnings", url,
        ]
        res = subprocess.run(
            cmd, capture_output=True, text=True, timeout=45,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        if res.returncode == 0 and res.stdout.strip():
            try:
                info = json.loads(res.stdout)
                channel_id = info.get("channel_id") or info.get("uploader_id")
                if not (channel_id and re.fullmatch(r"UC[\w-]{22}", str(channel_id))):
                    entries = info.get("entries") or []
                    if entries and isinstance(entries[0], dict):
                        channel_id = entries[0].get("channel_id")
                name = name or info.get("channel") or info.get("uploader") or info.get("title") or ""
            except json.JSONDecodeError:
                pass

    if not channel_id or not re.fullmatch(r"UC[\w-]{22}", str(channel_id)):
        raise ValueError(f"Не удалось определить YouTube-канал по ссылке: {raw}")

    # Уточняем название через RSS-фид (быстро и без API-ключей)
    try:
        feed_title, _ = fetch_channel_feed_with_meta(channel_id, limit=1, skip_shorts=False)
        if feed_title:
            name = feed_title
    except Exception:
        pass

    return {
        "channel_id": channel_id,
        "name": name or raw.strip(),
        "url": f"https://www.youtube.com/channel/{channel_id}",
        "input_url": url,
    }


def fetch_channel_feed_with_meta(
    channel_id: str, limit: int = 10, *, skip_shorts: bool = True
) -> tuple[str, list[dict]]:
    """Вернуть (название канала, список свежих видео) из официального RSS-фида YouTube."""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    xml_text = _http_get(url)
    root = ET.fromstring(xml_text)
    channel_name = (root.findtext("atom:title", default="", namespaces=YT_NS) or "").strip()
    videos: list[dict] = []
    for entry in root.findall("atom:entry", YT_NS):
        vid = (entry.findtext("yt:videoId", default="", namespaces=YT_NS) or "").strip()
        if not vid:
            continue
        link_el = entry.find("atom:link", YT_NS)
        href = (link_el.attrib.get("href", "") if link_el is not None else "")
        is_short = "/shorts/" in href
        if skip_shorts and is_short:
            continue
        title = (entry.findtext("atom:title", default="", namespaces=YT_NS) or "").strip()
        published = (entry.findtext("atom:published", default="", namespaces=YT_NS) or "").strip()
        group = entry.find("media:group", YT_NS)
        desc = ""
        if group is not None:
            desc = (group.findtext("media:description", default="", namespaces=YT_NS) or "").strip()
        videos.append({
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": title or vid,
            "published": published,
            "description": desc,
            "is_short": is_short,
        })
        if len(videos) >= limit:
            break
    return channel_name, videos


def fetch_channel_feed(channel_id: str, limit: int = 10, *, skip_shorts: bool = True) -> list[dict]:
    _, videos = fetch_channel_feed_with_meta(channel_id, limit=limit, skip_shorts=skip_shorts)
    return videos


def _ytdlp_base_cmd(cookies_browser: str = "") -> list[str]:
    ff = ffmpeg()
    cmd = [
        sys.executable, "-m", "yt_dlp",
        "--no-playlist", "--no-warnings", "--newline",
        "--retries", "5", "--fragment-retries", "5", "-N", "4",
        "--ffmpeg-location", str(ff),
    ]
    if shutil.which("node"):
        cmd += ["--js-runtimes", "node"]
    browser = (cookies_browser or "").strip().lower()
    if browser in ("chrome", "edge", "firefox", "brave", "opera", "vivaldi"):
        cmd += ["--cookies-from-browser", browser]
    return cmd


def download_video(
    url: str,
    dest_dir: Path | None = None,
    *,
    max_height: int = 1080,
    cookies_browser: str = "",
    cancel=lambda: False,
    progress=None,
) -> tuple[Path, dict]:
    """Скачать видео с YouTube в MP4 через yt-dlp. Возвращает (путь, метаданные)."""
    target_dir = dest_dir or (DATA / "downloads")
    target_dir.mkdir(parents=True, exist_ok=True)
    fmt = f"bv*[height<={max_height}]+ba/b[height<={max_height}]/b"
    out_tpl = str(target_dir / "%(id)s.%(ext)s")
    cmd = _ytdlp_base_cmd(cookies_browser) + [
        "--no-simulate",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "--write-info-json",
        "-o", out_tpl,
        "--print", "after_move:filepath",
        url,
    ]
    logger.info("Downloading YouTube video: %s", url)
    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    output_lines: list[str] = []
    try:
        assert proc.stdout is not None
        for raw_line in proc.stdout:
            if cancel():
                raise Cancelled("Скачивание остановлено")
            line = raw_line.strip()
            if not line:
                continue
            output_lines.append(line)
            m = _PROGRESS_RE.search(line)
            if m and progress:
                try:
                    progress(float(m.group(1)))
                except ValueError:
                    pass
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()

    if proc.returncode != 0:
        tail = "\n".join(output_lines[-15:])[-1800:]
        raise RuntimeError(f"Не удалось скачать видео с YouTube (код {proc.returncode}):\n{tail}")

    mp4_path: Path | None = None
    for ln in reversed(output_lines):
        candidate = Path(ln)
        if candidate.suffix.lower() in (".mp4", ".mkv", ".webm") and candidate.exists():
            mp4_path = candidate
            break
    if mp4_path is None:
        vid = extract_video_id(url)
        if vid:
            for ext in (".mp4", ".mkv", ".webm"):
                cand = target_dir / f"{vid}{ext}"
                if cand.exists():
                    mp4_path = cand
                    break
    if mp4_path is None or not mp4_path.exists():
        raise RuntimeError("yt-dlp завершился, но файл видео не найден")

    info: dict = {}
    info_json = mp4_path.with_suffix(".info.json")
    if info_json.exists():
        try:
            info = json.loads(info_json.read_text("utf-8"))
        except Exception:
            info = {}
    info.setdefault("id", mp4_path.stem)
    info.setdefault("webpage_url", url)
    info.setdefault("title", mp4_path.stem)
    return mp4_path, info
