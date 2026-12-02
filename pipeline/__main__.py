"""CLI конвейера: run / watch / process / doctor / channels / upload."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import shutil
import sys
from pathlib import Path

from . import fetch, orchestrator, transcribe, upload
from .config import Config
from .ai import api_key, preflight, request_json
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
    print(f"[{ok if api_key(cfg.root, cfg.select) else bad}] LLM-ключ      {key_env}"
          f"{' (задан)' if api_key(cfg.root, cfg.select) else ' (не задан)'}")
    print(f"[{ok if api_key(cfg.root, cfg.vision) else bad}] Vision-ключ   {cfg.vision.model}"
          f"; кадрирование {cfg.render.reframe}")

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
    bn_dur = f"{cfg.banner.duration:g} с" if cfg.banner.duration > 0 else "весь ролик"
    print(f"  верх. надпись: {'вкл' if cfg.banner.enabled else 'выкл'} "
          f"({bn_dur}, {cfg.banner.font}, {cfg.banner.font_size}px)")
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

    def _add_banner_args(p) -> None:
        g = p.add_mutually_exclusive_group()
        g.add_argument("--banner", dest="banner_enabled", action="store_true", default=None,
                       help="включить верхнюю надпись-контекст (лозунг)")
        g.add_argument("--no-banner", dest="banner_enabled", action="store_false", default=None,
                       help="выключить верхнюю надпись-контекст")
        p.add_argument("--banner-duration", type=float, default=None,
                       help="длительность показа верхней надписи в секундах (0 = весь ролик)")

    p_run = sub.add_parser("run", help="один полный проход (инбокс + каналы + выгрузка)")
    p_run.add_argument("--limit", type=int, default=None, help="сколько видео обработать за проход")
    p_run.add_argument("--force", action="store_true", help="пересобрать уже обработанные")
    _add_banner_args(p_run)

    p_watch = sub.add_parser("watch", help="работать постоянно: следить за папкой и каналами")
    _add_banner_args(p_watch)

    p_proc = sub.add_parser("process", help="обработать ссылку или файл")
    p_proc.add_argument("target")
    p_proc.add_argument("--force", action="store_true")
    _add_banner_args(p_proc)

    p_preview = sub.add_parser("preview-reframe", help="проверить кадрирование файла без пересборки клипов и распознавания")
    p_preview.add_argument("target")
    p_preview.add_argument("--start", type=float, default=0)
    p_preview.add_argument("--seconds", type=float, default=15)
    p_preview.add_argument("--banner-text", default=None, help="текст верхней надписи для превью")
    _add_banner_args(p_preview)

    p_settings = sub.add_parser("settings", help="открыть окно настроек (галочка верхней надписи и параметры)")
    p_settings.add_argument("--banner", choices=["on", "off"], default=None,
                            help="быстро включить/выключить верхнюю надпись в config.yaml без окна")
    p_settings.add_argument("--duration", type=float, default=None,
                            help="сохранить длительность показа верхней надписи (сек) в config.yaml")

    sub.add_parser("doctor", help="проверить окружение")
    p_studio = sub.add_parser("studio", help="открыть единую студию")
    p_studio.add_argument("--port", type=int, default=8765)
    p_studio.add_argument("--no-browser", action="store_true")

    p_ch = sub.add_parser("channels", help="каналы для автоскачивания")
    p_ch.add_argument("action", nargs="?", default="list", choices=["list", "add"])
    p_ch.add_argument("value", nargs="?")

    sub.add_parser("youtube-login", help="войти в YouTube (один раз)")
    sub.add_parser("models", help="скачать модель распознавания заранее (~3 ГБ)")
    sub.add_parser("configure-deepseek", help="сохранить API-ключ локально (скрытый ввод)")
    sub.add_parser("api-check", help="проверить текстовый и визуальный API (платные минимальные запросы)")
    sub.add_parser("upload-pending", help="выгрузить готовые, но неотправленные клипы")

    p_clean = sub.add_parser("clean", help="удалить временные файлы")
    p_clean.add_argument("--all", action="store_true", help="вместе со скачанными оригиналами")

    args = parser.parse_args(argv)

    if args.cmd == "studio":
        import subprocess
        launch = [sys.executable, str(Path(__file__).resolve().parents[1] / "studio" / "run.py"),
                  "--port", str(args.port)]
        if args.no_browser:
            launch.append("--no-browser")
        return subprocess.call(launch)

    if args.cmd == "settings":
        from .settings_ui import open_settings_window, update_yaml_settings
        if args.banner is not None or args.duration is not None:
            upd: dict = {}
            if args.banner is not None:
                upd["enabled"] = (args.banner == "on")
            if args.duration is not None:
                if args.duration < 0:
                    print("Ошибка: длительность должна быть >= 0", file=sys.stderr)
                    return 2
                upd["duration"] = float(args.duration)
            update_yaml_settings(Path(args.config), {"banner": upd})
            print(f"Настройки верхней надписи сохранены в {args.config}: {upd}")
            return 0
        return open_settings_window(args.config)

    try:
        cfg, tools, state = _boot(args)
    except PipelineError as e:
        print(f"Ошибка: {e}", file=sys.stderr)
        return 2

    if getattr(args, "banner_enabled", None) is not None:
        cfg.banner.enabled = bool(args.banner_enabled)
    if getattr(args, "banner_duration", None) is not None:
        cfg.banner.duration = max(0.0, float(args.banner_duration))

    if args.cmd == "doctor":
        return cmd_doctor(cfg, tools, state)

    if args.cmd == "configure-deepseek":
        key = getpass.getpass("DeepSeek API key (ввод скрыт): ").strip()
        if not key or any(c.isspace() for c in key):
            print("Ключ пустой или содержит пробелы.", file=sys.stderr)
            return 2
        # Fixed private path; custom providers may use their own configured paths.
        path = cfg.root / "secrets" / "deepseek_api_key.txt"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(key + "\n", encoding="utf-8")
        print("Ключ сохранён в secrets/deepseek_api_key.txt (исключён из Git).")
        return 0

    if args.cmd == "api-check":
        from .reframe import _image
        import tempfile
        try:
            result = request_json(cfg.root, cfg.select, [{"role": "user", "content": 'Return JSON {"ok":true}.'}], max_tokens=256)
            if result.get("ok") is not True:
                raise PipelineError("Текстовый API не подтвердил JSON")
            with tempfile.TemporaryDirectory(prefix="shorts-api-check-") as temp:
                image = Path(temp) / "test.jpg"
                run([tools.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "color=red:s=256x256", "-frames:v", "1", str(image)])
                result = request_json(cfg.root, cfg.vision, [{"role": "user", "content": [
                    {"type": "text", "text": 'What is the dominant color? Return JSON {"color":"red|green|blue|other"}.'}, _image(image),
                ]}], max_tokens=256)
                if result.get("color") != "red":
                    raise PipelineError("Vision API не распознал тестовое изображение")
            print("Текстовый и визуальный API работают.")
            return 0
        except PipelineError as e:
            print(str(e), file=sys.stderr)
            return 2

    if args.cmd == "preview-reframe":
        from .render import render_clip
        from .utils import ffprobe_info, media_duration
        import math
        try:
            source = Path(args.target).resolve()
            if not source.is_file():
                raise PipelineError("Исходный файл не найден")
            if not math.isfinite(args.start) or args.start < 0 or not math.isfinite(args.seconds) or not 1 <= args.seconds <= 120:
                raise PipelineError("Укажите start >= 0 и seconds от 1 до 120")
            duration = media_duration(ffprobe_info(tools.ffprobe, source))
            if args.start >= duration:
                raise PipelineError("Начало превью за пределами исходника")
            cached = cfg.work / source.stem / "transcript.json"
            transcript = json.loads(cached.read_text(encoding="utf-8")) if cached.exists() else None
            cfg.render.reframe = "smart"
            output = cfg.outbox / "previews" / f"{source.stem}_{args.start:g}_{args.seconds:g}.mp4"
            render_clip(cfg, tools, source, args.start, min(duration, args.start+args.seconds), output,
                        transcript=transcript, banner_text=args.banner_text)
            print(f"Превью: {output}")
            return 0
        except PipelineError as e:
            print(str(e), file=sys.stderr)
            return 2

    if args.cmd in ("process", "run", "watch"):
        try:
            preflight(cfg)
        except PipelineError as e:
            print(str(e), file=sys.stderr)
            return 2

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
    try:
        sys.exit(main())
    except PipelineError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        sys.exit(2)
