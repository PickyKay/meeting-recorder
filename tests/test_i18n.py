from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

from meetrec import i18n, prefs


@pytest.fixture(autouse=True)
def isolated_language(tmp_path, monkeypatch):
    monkeypatch.setattr(prefs, "PREFS_PATH", tmp_path / "console.json")
    i18n.use("ko")
    yield
    i18n.use("ko")


def test_default_korean_and_app_name():
    i18n._lang = None
    assert i18n.lang() == "ko"
    assert i18n.t("한국어", "English") == "한국어"
    assert i18n.app_name() == "미팅 녹취"


def test_use_and_invalid_code():
    i18n.use("en")
    assert i18n.t("한국어", "English") == "English"
    assert i18n.app_name() == "Meeting Recorder"
    i18n.use("bad")
    assert i18n.lang() == "ko"


def test_language_load_failure_falls_back_to_korean(monkeypatch):
    monkeypatch.setattr(prefs, "language", lambda: (_ for _ in ()).throw(OSError("unreadable")))
    i18n._lang = None
    assert i18n.lang() == "ko"


def test_set_lang_round_trip_through_prefs():
    i18n.set_lang("en")
    assert prefs.language() == "en"
    i18n._lang = None
    assert i18n.lang() == "en"
    i18n.set_lang("invalid")
    assert prefs.language() == "ko"
    assert i18n.lang() == "ko"


def test_checker_synthetic_source():
    path = Path(__file__).parents[1] / "tools" / "i18n_check.py"
    spec = importlib.util.spec_from_file_location("i18n_check", path)
    checker = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(checker)
    source = '''"""한글 문서"""
import logging
log = logging.getLogger(__name__)
x = "번역 필요"
y = t(f"한글 {x}", f"English {x}")
log.info("한글 로그")
z = "고정 데이터"  # i18n: keep
'''
    assert checker.check_source(source) == [(4, "번역 필요")]
