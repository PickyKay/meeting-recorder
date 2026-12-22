"""앱 UI 언어 선택."""

from __future__ import annotations

from . import prefs

LANGS = ("ko", "en")
_lang: str | None = None


def lang() -> str:
    global _lang
    if _lang is None:
        try:
            _lang = prefs.language()
        except Exception:
            _lang = "ko"
        if _lang not in LANGS:
            _lang = "ko"
    return _lang


def set_lang(code: str) -> None:
    global _lang
    code = code if code in LANGS else "ko"
    prefs.set_language(code)
    _lang = code


def use(code: str) -> None:
    global _lang
    _lang = code if code in LANGS else "ko"


def t(ko: str, en: str) -> str:
    return en if lang() == "en" else ko


def app_name() -> str:
    return t("미팅 녹취", "Meeting Recorder")
