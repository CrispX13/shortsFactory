"""Скачивание видео: yt-dlp для ссылок, RSS-фиды каналов для автообнаружения."""
from __future__ import annotations

import json
import logging
import re
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path

from .config import Config
from .utils import PipelineError, Tools, VIDEO_EXTS, run

LOG = logging.getLogger("shorts")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

YT_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}

_CHANNEL_ID_RE = re.compile(r'"(?:channelId|externalId)":"(UC[\w-]{22})"')


def _http_get(url: str, timeout: int = 30) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "ru,en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def resolve_channel_id(channel: str) -> str:
    """Принимает UC…, ссылку /channel/…, @handle или ссылку на канал."""
    channel = channel.strip()
    if re.fullmatch(r"UC[\w-]{22}", channel):
        return channel
    m = re.search(r"/channel/(UC[\w-]{22})", channel)
    if m:
        return m.group(1)
    html = _http_get(channel if channel.startswith("http") else f"https://www.youtube.com/{channel.lstrip('/')}")
    m = _CHANNEL_ID_RE.search(html)
    if not m:
        raise PipelineError(f"не удалось определить channel_id для «{channel}»")
    return m.group(1)


def channel_feed(channel_id: str, limit: int = 5) -> list[dict]:
    """Свежие видео канала через официальный RSS (без API-ключа)."""
    url = f"https://www.youtube.com/feeds/videos.xml?channel_id={channel_id}"
    xml = _http_get(url)
    root = ET.fromstring(xml)
    out = []
    for entry in root.findall("atom:entry", YT_NS)[:limit]:
        vid = entry.findtext("yt:videoId", default="", namespaces=YT_NS)
        if not vid:
            continue
        title = entry.findtext("atom:title", default="", namespaces=YT_NS)
        published = entry.findtext("atom:published", default="", namespaces=YT_NS)
        group = entry.find("media:group", YT_NS)
        desc = ""
        if group is not None:
            desc = group.findtext("media:description", default="", namespaces=YT_NS) or ""
        out.append({
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "title": title,
            "published": published,
            "description": desc,
        })
    return out


def _ytdlp_base(cfg: Config, tools: Tools) -> list[str]:
    cmd = tools.ytdlp + [
        "--no-playlist", "--no-warnings", "--newline",
        "--retries", "5", "--fragment-retries", "5", "-N", "4",
        # ffmpeg лежит в tools/, а не в PATH — иначе yt-dlp не склеит видео+звук
        "--ffmpeg-location", str(Path(tools.ffmpeg).parent),
    ]
    # yt-dlp с 2025 требует JS-рантайм для части роликов
    try:
        help_out = run(tools.ytdlp + ["--help"], timeout=60).stdout or ""
        if "--js-runtimes" in help_out:
            cmd += ["--js-runtimes", "node"]
    except Exception:
        pass
    if cfg.source.cookies_file:
        cf = cfg.root / cfg.source.cookies_file
        if cf.exists():
            cmd += ["--cookies", str(cf)]
        else:
            LOG.warning("cookies_file указан, но файла нет: %s", cf)
    if cfg.source.cookies_from_browser:
        cmd += ["--cookies-from-browser", cfg.source.cookies_from_browser]
    return cmd


def download(url: str, cfg: Config, tools: Tools, *, max_height: int | None = None) -> tuple[Path, dict]:
    """Скачать видео по ссылке. Возвращает (путь к видео, метаданные)."""
    cfg.downloads.mkdir(parents=True, exist_ok=True)
    h = max_height or cfg.source.max_height
    fmt = f"bv*[height<={h}]+ba/b[height<={h}]/b"

    cmd = _ytdlp_base(cfg, tools) + [
        "--no-simulate",
        "-f", fmt,
        "--merge-output-format", "mp4",
        "--write-info-json",
        "-o", str(cfg.downloads / "%(id)s.%(ext)s"),
        "--print", "after_move:filepath",
        url,
    ]
    LOG.info("скачивание: %s", url)
    res = run(cmd, timeout=7200)
    lines = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]
    path: Path | None = None
    for ln in reversed(lines):
        p = Path(ln)
        if p.suffix.lower() in VIDEO_EXTS and p.is_file():
            path = p
            break
    if path is None:
        raise PipelineError(
            f"yt-dlp не вернул путь к файлу для {url}\n"
            f"stdout: {(res.stdout or '')[-600:]}\nstderr: {(res.stderr or '')[-600:]}"
        )

    info: dict = {}
    info_json = path.with_suffix(".info.json")
    if info_json.exists():
        try:
            info = json.loads(info_json.read_text(encoding="utf-8"))
        except Exception:
            info = {}
    info.setdefault("id", path.stem)
    info.setdefault("webpage_url", url)
    LOG.info("готово: %s (%.0f МБ)", path.name, path.stat().st_size / 1e6)
    return path, info
