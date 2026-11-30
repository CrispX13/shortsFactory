"""Конфигурация конвейера: dataclass-схема + загрузка из YAML."""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .utils import PipelineError


def _build(cls, data: dict | None):
    """Собрать dataclass из словаря, игнорируя лишние ключи."""
    data = data or {}
    kwargs = {}
    for f in dataclasses.fields(cls):
        if f.name in data and data[f.name] is not None:
            kwargs[f.name] = data[f.name]
    return cls(**kwargs)


DEFAULT_HOOKS = [
    "секрет", "правда", "ошибк", "никогда", "всегда", "деньги", "бесплатн",
    "лучш", "худш", "впервые", "шок", "обман", "простой способ", "лайфхак",
    "почему", "как ", "никто", "запрещ", "не работает", "причин", "главн",
    "правил", "тест", "эксперимент", "ошибся", "провал", "успех", "$", "%",
]


@dataclass
class PathsCfg:
    inbox: str = "inbox"
    work: str = "work"
    outbox: str = "outbox"
    logs: str = "logs"
    data: str = "data"
    tools: str = "tools"


@dataclass
class ToolPaths:
    ffmpeg_path: str | None = None


@dataclass
class SourceCfg:
    mode: str = "both"               # inbox | channels | both
    channels: list[str] = field(default_factory=list)
    poll_minutes: int = 30
    videos_per_check: int = 3
    cookies_file: str | None = None
    cookies_from_browser: str | None = None
    max_height: int = 1080


@dataclass
class TranscribeCfg:
    engine: str = "faster-whisper"   # faster-whisper | openai
    model: str = "large-v3"
    device: str = "auto"             # auto | cuda | cpu
    compute_type: str | None = None  # float16 на GPU, int8 на CPU
    language: str | None = None      # null = автоопределение
    vad: bool = True
    beam_size: int = 5
    openai_api_key_env: str = "OPENAI_API_KEY"
    openai_base_url: str | None = None


@dataclass
class ClipCfg:
    count: int = 5
    min_seconds: float = 18.0
    max_seconds: float = 55.0
    target_seconds: float = 32.0
    pad_start: float = 0.15
    pad_end: float = 0.35
    min_gap: float = 1.5
    skip_first_seconds: float = 12.0
    skip_last_seconds: float = 8.0


@dataclass
class SelectCfg:
    provider: str = "llm"            # heuristic | llm
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-flash"
    api_key_env: str = "DEEPSEEK_API_KEY"
    api_key_file: str = "secrets/deepseek_api_key.txt"
    allow_fallback: bool = False
    timeout: int = 180
    hooks: list[str] = field(default_factory=lambda: list(DEFAULT_HOOKS))


@dataclass
class SubtitleCfg:
    enabled: bool = True
    style: str = "karaoke"           # karaoke | plain | none
    font: str = "Arial"
    font_size: int = 76
    bold: bool = True
    uppercase: bool = False
    outline: int = 6
    shadow: int = 0
    margin_v: int = 420
    margin_h: int = 70
    max_chars: int = 22
    color: str = "&H00FFFFFF"        # AABBGGRR, белый
    highlight: str = "&H0000FFFF"    # AABBGGRR, жёлтый


@dataclass
class BannerCfg:
    enabled: bool = False            # верхняя надпись-контекст (лозунг)
    duration: float = 7.0            # сколько секунд показывать (0 = весь ролик)
    font: str = "Arial Black"
    font_size: int = 92              # крупнее субтитров
    bold: bool = True
    uppercase: bool = False
    outline: int = 8                 # толстая чёрная обводка без фона
    shadow: int = 0
    margin_v: int = 220              # отступ сверху
    margin_h: int = 60
    max_chars: int = 20              # символов в строке
    color: str = "&H00FFFFFF"        # AABBGGRR, белый


@dataclass
class RenderCfg:
    width: int = 1080
    height: int = 1920
    fps: int = 30
    reframe: str = "smart"           # smart | blur | crop
    blur: int = 28
    encoder: str = "auto"            # auto | nvenc | x264
    crf: int = 20
    preset: str = "veryfast"
    audio_bitrate: str = "192k"
    loudnorm: bool = True
    bg_color: str = "black"


@dataclass
class VisionCfg:
    base_url: str = "https://api.deepseek.com/v1"
    model: str = "deepseek-flash"
    api_key_env: str = "DEEPSEEK_API_KEY"
    api_key_file: str = "secrets/deepseek_api_key.txt"
    timeout: int = 180
    sample_seconds: float = 1.0
    max_frames: int = 120
    batch_size: int = 12
    frame_width: int = 768
    min_confidence: float = 0.65
    min_shot_seconds: float = 1.5
    smoothing_seconds: float = 0.35


@dataclass
class UploadCfg:
    enabled: bool = False
    platform: str = "youtube"
    client_secret: str = "secrets/client_secret.json"
    token_file: str = "secrets/youtube_token.json"
    privacy: str = "private"         # private | unlisted | public
    category_id: str = "22"
    made_for_kids: bool = False
    title_suffix: str = " #shorts"
    description_template: str = (
        "{description}\n\n"
        "Фрагмент из видео «{source_title}»: {source_url}\n\n"
        "#shorts #нарезка {hashtags}"
    )
    tags: list[str] = field(default_factory=lambda: ["shorts", "нарезка", "лучшее"])


@dataclass
class Config:
    root: Path
    path: Path
    paths: PathsCfg
    tools: ToolPaths
    source: SourceCfg
    transcribe: TranscribeCfg
    clip: ClipCfg
    select: SelectCfg
    subtitles: SubtitleCfg
    render: RenderCfg
    upload: UploadCfg
    vision: VisionCfg = field(default_factory=VisionCfg)
    banner: BannerCfg = field(default_factory=BannerCfg)

    # ------------------------------------------------------------ каталоги
    def dir(self, name: str) -> Path:
        return self.root / getattr(self.paths, name)

    @property
    def inbox(self) -> Path:
        return self.dir("inbox")

    @property
    def work(self) -> Path:
        return self.dir("work")

    @property
    def outbox(self) -> Path:
        return self.dir("outbox")

    @property
    def logs(self) -> Path:
        return self.dir("logs")

    @property
    def data(self) -> Path:
        return self.dir("data")

    @property
    def tools_dir(self) -> Path:
        return self.dir("tools")

    @property
    def downloads(self) -> Path:
        return self.work / "downloads"

    def ensure_dirs(self) -> None:
        for p in (self.inbox, self.work, self.outbox, self.logs, self.data, self.tools_dir):
            p.mkdir(parents=True, exist_ok=True)

    # ------------------------------------------------------------ загрузка
    @classmethod
    def load(cls, path: str | Path = "config.yaml") -> "Config":
        path = Path(path).resolve()
        if not path.exists():
            raise PipelineError(f"нет файла конфигурации: {path}")
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        root = path.parent
        return cls(
            root=root,
            path=path,
            paths=_build(PathsCfg, raw.get("paths")),
            tools=_build(ToolPaths, raw.get("tools")),
            source=_build(SourceCfg, raw.get("source")),
            transcribe=_build(TranscribeCfg, raw.get("transcribe")),
            clip=_build(ClipCfg, raw.get("clip")),
            select=_build(SelectCfg, raw.get("select")),
            subtitles=_build(SubtitleCfg, raw.get("subtitles")),
            render=_build(RenderCfg, raw.get("render")),
            upload=_build(UploadCfg, raw.get("upload")),
            vision=_build(VisionCfg, raw.get("vision")),
            banner=_build(BannerCfg, raw.get("banner")),
        )
