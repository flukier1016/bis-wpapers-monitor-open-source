"""Interface language.

English is the source language. `_("text")` returns the text in the language chosen
with UI_LANG, or the English text itself when there is no translation. Chinese lives
in app/locales/zh.py; another language needs one more module there and one more line
in LANGUAGES.

The catalog is looked up when `_()` is called. Do not call it at import time: a
module-level constant would keep whatever language was active then.
"""
from __future__ import annotations

import importlib
import os

from dotenv import load_dotenv

from . import site_defaults

load_dotenv()

# language code -> value of the HTML lang attribute
LANGUAGES = {"en": "en", "zh": "zh-CN"}


def known(value: str) -> str:
    """The code of the language that a value such as zh_CN stands for, or nothing."""
    code = value.strip().lower().replace("_", "-").split("-")[0]
    return code if code in LANGUAGES else ""


def _choose(value: str) -> str:
    return known(value) or site_defaults.UI_LANG


LANG = _choose(os.getenv("UI_LANG", "") or site_defaults.UI_LANG)
_catalogs: dict[str, dict[str, str]] = {"en": {}}


def catalog(lang: str) -> dict[str, str]:
    if lang not in _catalogs:
        module = importlib.import_module(f"{__package__}.locales.{lang}")
        _catalogs[lang] = {**module.CATALOG, **site_defaults.TRANSLATIONS}
    return _catalogs[lang]


def _(text: str, context: str = "") -> str:
    """Translate `text`. `context` separates uses that need different translations."""
    entries = catalog(LANG)
    if context and (found := entries.get(f"{text}|{context}")):
        return found
    return entries.get(text, text)


def _n(singular: str, plural: str, count: int) -> str:
    """Pick the right form for `count` and fill in {count}."""
    return _(singular if count == 1 else plural).format(count=count)


def html_lang() -> str:
    return LANGUAGES[LANG]
