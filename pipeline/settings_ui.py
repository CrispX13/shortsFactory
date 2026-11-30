"""Окно настроек конвейера (Tkinter) и сохранение параметров в config.yaml."""
from __future__ import annotations

import re
import shutil
from pathlib import Path
from typing import Any

import yaml

from .config import Config


def _format_yaml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        return f"{value:g}" if not value.is_integer() else f"{value:.1f}"
    if isinstance(value, int):
        return str(value)
    return str(value)


def update_yaml_settings(path: Path, updates: dict[str, dict[str, Any]]) -> None:
    """Обновить значения секций в config.yaml, сохраняя комментарии и форматирование."""
    path = Path(path).resolve()
    if not path.exists():
        example = path.with_name("config.example.yaml")
        if example.exists():
            shutil.copyfile(example, path)
        else:
            path.write_text("", encoding="utf-8")

    text = path.read_text(encoding="utf-8")
    lines = text.splitlines()

    for section, kv in updates.items():
        sec_re = re.compile(rf"^{re.escape(section)}:\s*(?:#.*)?$")
        sec_idx = next((i for i, ln in enumerate(lines) if sec_re.match(ln)), None)

        if sec_idx is None:
            if lines and lines[-1].strip():
                lines.append("")
            lines.append(f"{section}:")
            for k, v in kv.items():
                lines.append(f"  {k}: {_format_yaml_scalar(v)}")
            continue

        sec_end = len(lines)
        for i in range(sec_idx + 1, len(lines)):
            ln = lines[i]
            if ln.strip() and not ln.lstrip().startswith("#") and not ln.startswith((" ", "\t")):
                sec_end = i
                break

        for k, v in kv.items():
            key_re = re.compile(rf"^(\s+{re.escape(k)}:\s*)([^#\n]*?)(\s*#.*)?$")
            replaced = False
            for i in range(sec_idx + 1, sec_end):
                m = key_re.match(lines[i])
                if m:
                    prefix, _old_val, comment = m.group(1), m.group(2), m.group(3) or ""
                    val_str = _format_yaml_scalar(v)
                    if comment:
                        pad = max(1, len(_old_val) - len(val_str)) if len(_old_val) >= len(val_str) else 2
                        lines[i] = f"{prefix}{val_str}{' ' * pad}{comment.lstrip()}"
                    else:
                        lines[i] = f"{prefix}{val_str}"
                    replaced = True
                    break
            if not replaced:
                insert_at = sec_end
                while insert_at > sec_idx + 1 and not lines[insert_at - 1].strip():
                    insert_at -= 1
                lines.insert(insert_at, f"  {k}: {_format_yaml_scalar(v)}")
                sec_end += 1

    new_text = "\n".join(lines) + "\n"
    # Проверяем, что итоговый YAML остаётся валидным
    yaml.safe_load(new_text)
    path.write_text(new_text, encoding="utf-8")


def open_settings_window(config_path: str | Path = "config.yaml") -> int:
    """Открыть графическое окно настроек с галочкой верхней надписи-контекста."""
    import tkinter as tk
    from tkinter import messagebox, ttk

    path = Path(config_path).resolve()
    if not path.exists():
        example = path.with_name("config.example.yaml")
        if example.exists():
            shutil.copyfile(example, path)
    cfg = Config.load(path)

    root = tk.Tk()
    root.title("Конвейер Shorts — Настройки")
    root.geometry("560x500")
    root.resizable(False, False)

    pad = {"padx": 14, "pady": 6}
    main = ttk.Frame(root, padding=16)
    main.pack(fill="both", expand=True)

    # --- Блок: Верхняя надпись-контекст (лозунг) ---
    banner_box = ttk.LabelFrame(
        main,
        text=" Верхняя надпись-контекст (лозунг сверху видео) ",
        padding=12,
    )
    banner_box.pack(fill="x", pady=(0, 12))

    var_banner_enabled = tk.BooleanVar(value=bool(cfg.banner.enabled))
    var_banner_uppercase = tk.BooleanVar(value=bool(cfg.banner.uppercase))
    var_banner_duration = tk.StringVar(value=f"{cfg.banner.duration:g}")
    var_banner_font_size = tk.StringVar(value=str(cfg.banner.font_size))
    var_banner_outline = tk.StringVar(value=str(cfg.banner.outline))
    var_banner_margin_v = tk.StringVar(value=str(cfg.banner.margin_v))
    var_banner_max_chars = tk.StringVar(value=str(cfg.banner.max_chars))

    chk_banner = ttk.Checkbutton(
        banner_box,
        text="Добавлять верхнюю надпись-контекст (лозунг) к каждому видео",
        variable=var_banner_enabled,
    )
    chk_banner.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))

    fields = [
        ("Через сколько секунд скрывать (0 = весь ролик):", var_banner_duration),
        ("Размер шрифта верхней надписи (px):", var_banner_font_size),
        ("Толщина чёрной обводки:", var_banner_outline),
        ("Отступ сверху кадра (px):", var_banner_margin_v),
        ("Макс. символов в одной строке:", var_banner_max_chars),
    ]
    for idx, (label_text, var) in enumerate(fields, start=1):
        ttk.Label(banner_box, text=label_text).grid(row=idx, column=0, sticky="w", pady=3)
        ttk.Entry(banner_box, textvariable=var, width=10).grid(row=idx, column=1, sticky="e", padx=(12, 0), pady=3)

    chk_caps = ttk.Checkbutton(
        banner_box,
        text="Писать верхнюю надпись ЗАГЛАВНЫМИ буквами (CAPS)",
        variable=var_banner_uppercase,
    )
    chk_caps.grid(row=len(fields) + 1, column=0, columnspan=2, sticky="w", pady=(6, 0))
    banner_box.columnconfigure(0, weight=1)

    # --- Блок: Общие настройки клипов и субтитров ---
    general_box = ttk.LabelFrame(main, text=" Основные параметры ", padding=12)
    general_box.pack(fill="x", pady=(0, 12))

    var_subs_enabled = tk.BooleanVar(value=bool(cfg.subtitles.enabled))
    var_upload_enabled = tk.BooleanVar(value=bool(cfg.upload.enabled))
    var_clip_count = tk.StringVar(value=str(cfg.clip.count))

    ttk.Checkbutton(
        general_box,
        text="Вжигать караоке-субтитры снизу видео",
        variable=var_subs_enabled,
    ).grid(row=0, column=0, columnspan=2, sticky="w", pady=3)

    ttk.Checkbutton(
        general_box,
        text="Автовыгрузка готовых клипов на YouTube",
        variable=var_upload_enabled,
    ).grid(row=1, column=0, columnspan=2, sticky="w", pady=3)

    ttk.Label(general_box, text="Количество клипов из одного видео:").grid(row=2, column=0, sticky="w", pady=3)
    ttk.Entry(general_box, textvariable=var_clip_count, width=10).grid(row=2, column=1, sticky="e", padx=(12, 0), pady=3)
    general_box.columnconfigure(0, weight=1)

    status_var = tk.StringVar(value=f"Файл настроек: {path.name}")
    status_lbl = ttk.Label(main, textvariable=status_var, foreground="#2e7d32")
    status_lbl.pack(anchor="w", pady=(4, 10))

    def on_save() -> None:
        try:
            duration = float(var_banner_duration.get().strip().replace(",", "."))
            font_size = int(var_banner_font_size.get().strip())
            outline = int(var_banner_outline.get().strip())
            margin_v = int(var_banner_margin_v.get().strip())
            max_chars = int(var_banner_max_chars.get().strip())
            clip_count = int(var_clip_count.get().strip())
            if duration < 0 or font_size < 20 or outline < 0 or margin_v < 0 or max_chars < 8 or clip_count < 1:
                raise ValueError("Проверьте числовые значения")
        except ValueError:
            messagebox.showerror(
                "Ошибка в настройках",
                "Проверьте числовые поля (длительность >= 0, шрифт >= 20, символов >= 8).",
            )
            return

        update_yaml_settings(
            path,
            {
                "banner": {
                    "enabled": bool(var_banner_enabled.get()),
                    "duration": duration,
                    "font_size": font_size,
                    "outline": outline,
                    "margin_v": margin_v,
                    "max_chars": max_chars,
                    "uppercase": bool(var_banner_uppercase.get()),
                },
                "subtitles": {
                    "enabled": bool(var_subs_enabled.get()),
                },
                "upload": {
                    "enabled": bool(var_upload_enabled.get()),
                },
                "clip": {
                    "count": clip_count,
                },
            },
        )
        state_txt = "ВКЛЮЧЕНА" if var_banner_enabled.get() else "ВЫКЛЮЧЕНА"
        status_var.set(f"Сохранено в {path.name} (верхняя надпись: {state_txt})")

    btn_frame = ttk.Frame(main)
    btn_frame.pack(fill="x", side="bottom")
    ttk.Button(btn_frame, text="Сохранить", command=on_save).pack(side="right", padx=(8, 0))
    ttk.Button(btn_frame, text="Закрыть", command=root.destroy).pack(side="right")

    root.mainloop()
    return 0
