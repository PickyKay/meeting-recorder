"""실시간 번역 앱 설정·선호도 연결 테스트."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from meetrec import config, prefs


def test_live_preference_round_trip(tmp_path, monkeypatch):
    monkeypatch.setattr(prefs, "PREFS_PATH", tmp_path / "console.json")

    assert prefs.live_enabled() is False
    prefs.set_live_enabled(True)
    assert prefs.live_enabled() is True
    assert prefs.load()["live_enabled"] is True
    prefs.set_live_enabled(False)
    assert prefs.live_enabled() is False

    assert prefs.live_engine() == "local"
    prefs.set_live_engine("claude:fable")
    assert prefs.live_engine() == "claude:fable"
    prefs.set_live_engine("unknown")
    assert prefs.live_engine() == "local"


def test_live_config_defaults_and_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    models = tmp_path / "models"
    models.mkdir()
    (models / "z-last.gguf").touch()
    first = models / "a-first.gguf"
    first.touch()

    cfg = config.load_config(tmp_path / "missing.yaml")

    assert cfg["live"] == {
        "terms_file": str(tmp_path / "terms.csv"),
        "translate": {
            "enabled": True, "server": "llama-server", "model": str(first),
            "claude_timeout_sec": 4.5, "claude_rotate_every": 40,
        },
        "silence_sec": 0.5,
        "max_chunk_sec": 9.0,
        "interim_sec": 1.2,
        "context_margin_sec": 2.0,
        "soft_cut_sec": 4.0,
        "soft_pause_sec": 0.25,
    }
    assert cfg["hotkey_pause"] == "ctrl+alt+cmd+p"


def test_live_config_keeps_explicit_files(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    path = tmp_path / "config.yaml"
    path.write_text(
        "live:\n"
        "  terms_file: /tmp/company-terms.csv\n"
        "  translate:\n"
        "    model: /tmp/hy-mt.gguf\n",
        encoding="utf-8",
    )

    live = config.load_config(path)["live"]

    assert live["terms_file"] == "/tmp/company-terms.csv"
    assert live["translate"]["model"] == "/tmp/hy-mt.gguf"
    assert live["translate"]["enabled"] is True


@pytest.mark.skipif(config.IS_WINDOWS, reason="MEETREC_DATA_DIR는 macOS 전용")
def test_meetrec_data_dir_environment(tmp_path):
    env = dict(os.environ, MEETREC_DATA_DIR=str(tmp_path))
    out = subprocess.check_output(
        [sys.executable, "-c", "from meetrec.config import DATA_DIR; print(DATA_DIR)"],
        cwd=Path(__file__).resolve().parent.parent,
        env=env,
        text=True,
    )

    assert Path(out.strip()) == tmp_path


def test_console_contains_live_controls():
    html = (Path(__file__).resolve().parent.parent / "meetrec" / "console.html").read_text(encoding="utf-8")

    for value in ("set_live", "set_live_engine", "set_share", "open_live", "copy_share",
                  "liveQr", "claude:fable", "liveEngineNote"):
        assert value in html

    for value in ("set_summary_engine", "summaryEngine", "Summary after meeting (KO/EN)",
                  "Only the transcript text is sent to Claude"):
        assert value in html
