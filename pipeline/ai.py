"""Shared API credentials and bounded JSON requests; never log keys or bodies."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
from urllib.parse import urlparse

from .utils import PipelineError

LOG = logging.getLogger("shorts")


def api_key(root: Path, settings) -> str | None:
    key = os.environ.get(settings.api_key_env, "").strip()
    if not key and settings.api_key_file:
        path = root / settings.api_key_file
        if path.is_file():
            key = path.read_text(encoding="utf-8-sig").strip()
    return key or None


def require_key(root: Path, settings) -> str:
    key = api_key(root, settings)
    if not key:
        raise PipelineError(
            f"Нет API-ключа: задайте {settings.api_key_env} или сохраните ключ "
            f"в {settings.api_key_file}. Можно выполнить run.cmd configure-deepseek."
        )
    return key


def preflight(cfg) -> None:
    if cfg.select.provider in ("llm", "openai", "deepseek", "api") and not cfg.select.allow_fallback:
        require_key(cfg.root, cfg.select)
    if cfg.render.reframe == "smart":
        from .reframe import validate_settings
        validate_settings(cfg)
        require_key(cfg.root, cfg.vision)


def request_json(root: Path, settings, messages: list[dict], *, max_tokens: int = 6000,
                 _json_retry: bool = True) -> dict:
    from openai import OpenAI

    key = require_key(root, settings)
    extra = {}
    if urlparse(settings.base_url).hostname == "api.deepseek.com":
        extra = {"extra_body": {"thinking": {"type": "disabled"}}}
    try:
        with OpenAI(api_key=key, base_url=settings.base_url,
                    timeout=settings.timeout, max_retries=2) as client:
            response = client.chat.completions.create(
                model=settings.model, messages=messages, temperature=0.2,
                response_format={"type": "json_object"}, max_tokens=max_tokens, **extra,
            )
        choice = response.choices[0]
        if choice.finish_reason != "stop":
            raise PipelineError("API не завершил JSON-ответ; уменьшите размер пакета")
        raw = (choice.message.content or "").strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        try:
            result = json.loads(raw)
        except json.JSONDecodeError:
            if _json_retry:
                LOG.warning("API %s вернул некорректный JSON; одна повторная попытка", settings.model)
                return request_json(root, settings, messages, max_tokens=max_tokens, _json_retry=False)
            raise PipelineError("API дважды вернул некорректный JSON") from None
        if not isinstance(result, dict):
            raise PipelineError("API вернул JSON другого типа")
        usage = response.usage
        if usage:
            LOG.info("API %s: вход %s, выход %s токенов", settings.model,
                     usage.prompt_tokens, usage.completion_tokens)
        return result
    except PipelineError:
        raise
    except Exception as exc:
        # SDK error bodies can contain request data. Only report type/status.
        status = getattr(exc, "status_code", None)
        raise PipelineError(f"Ошибка API {settings.model}: {type(exc).__name__}"
                            + (f" (HTTP {status})" if status else "")) from None
