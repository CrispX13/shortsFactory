"""CLI конвейера: run / watch / process / doctor / channels / upload."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import fetch, orchestrator, transcribe, upload
from .config import Config
from .state import State
from .utils import PipelineError, Tools, ensure_nvidia_dlls, fmt_time, human_size, run, setup_logging


def _boot(args) -> tuple[Config, Tools, State]:
    cfg = Config.load(args.config)
    cfg.ensure_dirs()
    setup_logging(cfg.logs, verbose=args.verbose)
    ensure_nvidia_dlls()
    tools = Tools.discover(cfg.tools_dir, {"ffmpeg_path": cfg.tools.ffmpeg_path})
    state = State(cfg.data / "state.db")
    return cfg, tools, state


def cmd_doctor(cfg: Config, tools: Tools, state: State) -> int:
    ok, bad = "OK  ", "НЕТ "
    print("\nДиагностика окружения\n" + "-" * 60)

    print(f"[{ok}] ffmpeg        {tools.ffmpeg}")
    try:
        filters = run([tools.ffmpeg, "-hide_banner", "-filters"], timeout=60).stdout or ""
        has_ass = " ass " in filters and " subtitles " in filters
    except Exception:
        has_ass = False
    print(f"[{ok if has_ass else bad}] libass        {'есть (фильтр ass/subtitles)' if has_ass else 'нет — субтитры не вжечь'}")
    print(f"[{ok if tools.has_nvenc() else bad}] NVENC         {'h264_nvenc доступен' if tools.has_nvenc() else 'только CPU (libx264)'}")
    print(f"[{ok if os.path.exists(tools.ffprobe) else bad}] ffprobe       {tools.ffprobe}")
    try:
        ver = (run(tools.ytdlp + ["--version"], timeout=60).stdout or "").strip().splitlines()[-1]
        print(f"[{ok}] yt-dlp        {ver}")
    except Exception as e:
        print(f"[{bad}] yt-dlp        {e}")
    node = shutil.which("node")
    print(f"[{ok if node else bad}] node.js       {node or 'нет (часть видео YouTube может не скачиваться)'}")

    try:
        import ctranslate2
        n = ctranslate2.get_cuda_device_count()
        print(f"[{ok if n else bad}] CUDA          устройств: {n}")
    except Exception as e:
        print(f"[{bad}] CUDA          {e}")

    for mod in ("faster_whisper", "openai", "googleapiclient"):
        try:
            __import__(mod)
            print(f"[{ok}] python        {mod}")
        except Exception as e:
            print(f"[{bad}] python        {mod}: {e}")

    total, used, free = shutil.disk_usage(cfg.root)
    print(f"[{ok if free > 5e9 else bad}] диск          свободно {human_size(free)} из {human_size(total)}")

    key_env = cfg.select.api_key_env
    print(f"[{ok if os.environ.get(key_env) else bad}] LLM-ключ      {key_env}"
          f"{' (задан)' if os.environ.get(key_env) else ' (не задан → эвристика)'}")

    secret = cfg.root / cfg.upload.client_secret
    token = cfg.root / cfg.upload.token_file
    print(f"[{ok if secret.exists() else bad}] YT client     {secret.relative_to(cfg.root)}")
    print(f"[{ok if token.exists() else bad}] YT токен      {token.relative_to(cfg.root)}")

    chans = orchestrator.load_channels(cfg)
    print(f"[{ok if chans else bad}] каналы        {len(chans)}")
    inbox = orchestrator.scan_inbox(cfg)
    print(f"[{ok}] инбокс        {len(inbox)} файл(ов) в {cfg.inbox.name}/")
    print(f"[{ok}] база          {state.stats()}")

    print("\nНастройки клипов:")
    print(f"  длина {cfg.clip.min_seconds:.0f}–{cfg.clip.max_seconds:.0f} с, "
          f"штук на видео: {cfg.clip.count}")
    print(f"  субтитры: {cfg.subtitles.style if cfg.subtitles.enabled else 'выкл'} "
          f"({cfg.subtitles.font}, {cfg.subtitles.font_size}px)")
    print(f"  выход: {cfg.render.width}x{cfg.render.height}@{cfg.render.fps}, "
          f"reframe={cfg.render.reframe}, encoder={cfg.render.encoder}")
    print(f"  выгрузка: {'вкл' if cfg.upload.enabled else 'выкл'} "
          f"({cfg.upload.platform}, {cfg.upload.privacy})")
    print(f"  расшифровка: {cfg.transcribe.engine} / {cfg.transcribe.model} "
          f"(device={cfg.transcribe.device})")
    return 0


def cmd_channels(cfg: Config, tools: Tools, state: State, action: str, value: str | None) -> int:
    if action in ("list", None):
        chans = orchestrator.load_channels(cfg)
        if not chans:
            print("Список пуст. Добавьте: run.cmd channels add https://www.youtube.com/@channel_handle")
        for c in chans:
            try:
                print(f"  {fetch.resolve_channel_id(c)}  <-  {c}")
            except Exception as e:
                print(f"  ???  {c}  ({e})")
        return 0
    if action == "add" and value:
        print(orchestrator.add_channel(cfg, value))
        return 0
    print("Использование: channels list | channels add <ссылка на канал>")
    return 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pipeline",
        description="Конвейер Shorts: видео → расшифровка → лучшие моменты → вертикальные клипы с субтитрами → выгрузка",
    )
    parser.add_argument("--config", default="config.yaml", help="путь к config.yaml")
    parser.add_argument("-v", "--verbose", action="store_true", help="подробный лог")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_run = sub.add_parser("run", help="один полный проход (инбокс + каналы + выгрузка)")
    p_run.add_argument("--limit", type=int, default=None, help="сколько видео обработать за проход")
    p_run.add_argument("--force", action="store_true", help="пересобрать уже обработанные")

    sub.add_parser("watch", help="работать постоянно: следить за папкой и каналами")

    p_proc = sub.add_parser("process", help="обработать ссылку или файл")
    p_proc.add_argument("target")
    p_proc.add_argument("--force", action="store_true")

    sub.add_parser("doctor", help="проверить окружение")

    p_studio = sub.add_parser("studio", help="открыть локальную студию Shorts")
    p_studio.add_argument("--port", type=int, default=8765)
    p_studio.add_argument("--no-browser", action="store_true")

    p_ch = sub.add_parser("channels", help="каналы для автоскачивания")
    p_ch.add_argument("action", nargs="?", default="list", choices=["list", "add"])
    p_ch.add_argument("value", nargs="?")

    sub.add_parser("youtube-login", help="войти в YouTube (один раз)")
    sub.add_parser("models", help="скачать модель распознавания заранее (~3 ГБ)")
    sub.add_parser("upload-pending", help="выгрузить готовые, но неотправленные клипы")

    p_clean = sub.add_parser("clean", help="удалить временные файлы")
    p_clean.add_argument("--all", action="store_true", help="вместе со скачанными оригиналами")

    args = parser.parse_args(argv)

    try:
        cfg, tools, state = _boot(args)
    except PipelineError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 2

    if args.cmd == "doctor":
        return cmd_doctor(cfg, tools, state)

    if args.cmd == "studio":
        from .studio import serve
        try:
            serve(cfg, tools, state, port=args.port, open_browser=not args.no_browser)
        except (OSError, OverflowError) as exc:
            print(f"Не удалось запустить студию: {exc}", file=sys.stderr)
            return 2
        return 0

    if args.cmd == "channels":
        return cmd_channels(cfg, tools, state, args.action, args.value)

    if args.cmd == "youtube-login":
        upload.login(cfg)
        print("Готово: токен сохранён.")
        return 0

    if args.cmd == "models":
        print(transcribe.ensure_model(cfg))
        return 0

    if args.cmd == "upload-pending":
        n = orchestrator.upload_pending(cfg, state, limit=50)
        print(f"Выгружено: {n}")
        return 0

    if args.cmd == "process":
        target = args.target
        if target.startswith(("http://", "https://")):
            path, info = fetch.download(target, cfg, tools)
            clips = orchestrator.process_video(cfg, tools, state, path,
                                               url=target, title=info.get("title"),
                                               force=args.force)
        else:
            path = Path(target)
            if not path.exists():
                print(f"Файл не найден: {path}", file=sys.stderr)
                return 2
            clips = orchestrator.process_video(cfg, tools, state, path, force=args.force)
        print(f"\nКлипов готово: {len(clips)}")
        for c in clips:
            print(f"  {fmt_time(c.get('start_s') or 0)}–{fmt_time(c.get('end_s') or 0)}  "
                  f"{c.get('title')}  ->  {c.get('file')}")
        return 0

    if args.cmd == "run":
        summary = orchestrator.run_once(cfg, tools, state, limit=args.limit, force=args.force)
        print(f"\nИтог: обработано {summary['processed']}, клипов {summary['clips']}, "
              f"выгружено {summary['uploaded']}")
        return 0

    if args.cmd == "watch":
        orchestrator.watch(cfg, tools, state)
        return 0

    if args.cmd == "clean":
        _clean(cfg, keep_downloads=not args.all)
        return 0

    return 1


def _clean(cfg: Config, *, keep_downloads: bool) -> None:
    for name in ("processed", "downloads"):
        if name == "downloads" and keep_downloads:
            continue
        d = cfg.work / name
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)
            print(f"удалено: {d}")


if __name__ == "__main__":
    sys.exit(main())
