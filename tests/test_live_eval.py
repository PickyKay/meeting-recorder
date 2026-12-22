"""실시간 평가 결과 집계 테스트."""

from __future__ import annotations

import sys

from tools import live_eval


def _row(line: int, t0: float, t1: float, lang: str = "ko") -> dict:
    return {
        "line": line, "t0": t0, "t1": t1, "lang": lang,
        "expected": {"src": [], "tr": []},
    }


def test_build_results_counts_sentence_events_and_neighbour_merges():
    rows = [_row(1, 0, 1), _row(2, 1, 2), _row(3, 2, 3, "en")]
    events = [
        {"type": "sentence", "id": 1, "t0": 0, "t1": 2, "lang": "ko", "text": "합쳐진 문장"},
        {"type": "sentence", "id": 2, "t0": 2, "t1": 3, "lang": "en", "text": "separate"},
    ]

    results, totals = live_eval.build_results(rows, events)

    assert len(results) == 3
    assert totals["sentence_events"] == 2
    assert totals["merged_lines"] == 2
    report = live_eval.report_markdown(results, totals)
    assert "Sentence events: 2" in report
    assert "Script lines merged with a neighbour: 2" in report


def test_main_silence_default_and_override(monkeypatch, tmp_path):
    received = []
    monkeypatch.setattr(live_eval, "evaluate", lambda args: received.append(args) or 0)
    base = ["live_eval.py", "--script", str(tmp_path / "script.txt"),
            "--out", str(tmp_path / "out")]

    monkeypatch.setattr(sys, "argv", base)
    assert live_eval.main() == 0
    assert received[-1].silence_sec == 0.6
    assert received[-1].gap_min == 0.7
    assert received[-1].gap_max == 1.6
    assert received[-1].max_chunk_sec == 9.0
    assert received[-1].soft_cut_sec == 0.0
    assert received[-1].soft_pause_sec == 0.25
    assert received[-1].interim_sec == 1.0

    monkeypatch.setattr(sys, "argv", [*base, "--silence-sec", "0.9"])
    assert live_eval.main() == 0
    assert received[-1].silence_sec == 0.9


def test_build_results_reports_first_source_and_stage_latencies():
    rows = [_row(1, 0, 1)]
    rows[0].update(first_wall=10.0, end_wall=12.0)
    events = [
        {"type": "status", "pending": "중간 원문", "received_at": 10.4},
        {"type": "sentence", "id": 1, "t0": 0, "t1": 1, "lang": "ko",
         "text": "완성 원문", "at": 12.1, "received_at": 12.2, "lat_ms": 100},
        {"type": "translation", "id": 1, "text": "source", "at": 12.3,
         "received_at": 12.35,
         "stages": {"close": 10, "queue": 20, "asr": 30, "hold": 40,
                    "tr_queue": 50, "tr": 60}},
    ]

    results, totals = live_eval.build_results(rows, events)

    assert results[0]["first_text_ms"] == 400
    assert results[0]["source_ms"] == 200
    assert totals["first_text_ms"] == {"median": 400, "max": 400}
    assert totals["source_ms"] == {"median": 200, "max": 200}
    assert totals["stages"]["asr"] == {"median": 30, "max": 30}
    assert totals["stages"]["sse"] == {"median": 50, "max": 50}
    report = live_eval.report_markdown(results, totals)
    assert "First text median / max: 400 / 400 ms" in report
    assert "| sse | 50 | 50 |" in report
