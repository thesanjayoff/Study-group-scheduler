"""Localization loader for English ('en') and Tamil Unicode ('ta')."""

from __future__ import annotations

import json
from pathlib import Path

from nerananbar.config import APP_NAME, APP_NAME_TA, settings


_LOCALES_DIR = Path(__file__).parent / "locales"
_CACHE: dict[str, dict[str, str]] = {}


def load_locale(lang: str) -> dict[str, str]:
    code = lang if lang in settings.supported_locales else settings.default_locale
    if code not in _CACHE:
        path = _LOCALES_DIR / f"{code}.json"
        _CACHE[code] = json.loads(path.read_text(encoding="utf-8"))
    return _CACHE[code]


def normalize_lang(lang: str | None) -> str:
    if not lang:
        return settings.default_locale
    short = lang.strip().lower()[:2]
    return short if short in settings.supported_locales else settings.default_locale


def get_app_display_name(lang: str) -> str:
    return APP_NAME_TA if normalize_lang(lang) == "ta" else APP_NAME


def translator(lang: str):
    bundle = load_locale(normalize_lang(lang))
    fallback = load_locale("en")

    def t(key: str, default: str | None = None) -> str:
        return bundle.get(key) or fallback.get(key) or default or key

    return t
