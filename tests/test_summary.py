"""Claude CLI 요약 호출·정리·표시 테스트. 실제 CLI나 네트워크는 쓰지 않는다."""

from __future__ import annotations

import json

import pytest

from meetrec import claudecli, summary


def _fake_claude(tmp_path):
    script = tmp_path / "fake-claude"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys, time\n"
        "text = sys.stdin.read()\n"
        "dump = os.environ.get('FAKE_CLAUDE_DUMP')\n"
        "if dump:\n"
        "    with open(dump, 'w', encoding='utf-8') as file:\n"
        "        json.dump({'argv': sys.argv[1:], 'stdin': text, 'stdin_len': len(text), "
        "'pythonhome': os.environ.get('PYTHONHOME')}, file, ensure_ascii=False)\n"
        "mode = os.environ.get('FAKE_CLAUDE_MODE', 'normal')\n"
        "if mode == 'exit': sys.exit(3)\n"
        "if mode == 'hang': time.sleep(5)\n"
        "data = {\n"
        "  'decisions_ko': [' 결정 ', '', 7], 'actions_ko': ['담당: 작업'], 'points_ko': ['요점'],\n"
        "  'decisions_en': [' decision '], 'actions_en': ['owner: task'], 'points_en': ['point']}\n"
        "if mode == 'clean':\n"
        "    data['decisions_ko'] = [str(i) * 500 for i in range(1, 8)]\n"
        "    data['actions_ko'] = [str(i) for i in range(10)]\n"
        "    data['points_ko'] = [' ', 3, 'valid']\n"
        "if mode == 'empty': data = {key: [] for key in data}\n"
        "out = {'is_error': mode == 'error', 'total_cost_usd': 0.125}\n"
        "if mode == 'result': out['result'] = 'prefix ' + json.dumps(data, ensure_ascii=False) + ' suffix'\n"
        "else: out['structured_output'] = data\n"
        "print(json.dumps(out, ensure_ascii=False))\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_summarize_structured_output_and_cli_inputs(tmp_path, monkeypatch):
    binary = _fake_claude(tmp_path)
    dump = tmp_path / "dump.json"
    monkeypatch.setenv("FAKE_CLAUDE_DUMP", str(dump))
    monkeypatch.setenv("PYTHONHOME", "/should-not-leak")

    result = summary.summarize(
        "[00:00:01] 회의 내용", "샘플 회의", "claude:sonnet",
        ["Sample Term = 샘플 용어"], claude_bin=str(binary),
    )

    assert result["ko"]["decisions"] == ["결정"]
    assert result["en"]["actions"] == ["owner: task"]
    assert result["engine"] == "claude:sonnet" and result["cost_usd"] == pytest.approx(0.125)
    assert result["sec"] >= 0
    received = json.loads(dump.read_text(encoding="utf-8"))
    assert received["pythonhome"] is None
    assert received["stdin"].startswith("Meeting title: 샘플 회의\n\n[00:00:01]")
    argv = received["argv"]
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--tools") + 1] == ""
    assert "Sample Term = 샘플 용어" in argv[argv.index("--system-prompt") + 1]
    schema = json.loads(argv[argv.index("--json-schema") + 1])
    assert schema["additionalProperties"] is False and len(schema["required"]) == 6


def test_summarize_result_fallback_and_cleaning(tmp_path, monkeypatch):
    binary = _fake_claude(tmp_path)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "result")
    result = summary.summarize("text", "title", "claude:haiku", claude_bin=str(binary))
    assert result["en"]["decisions"] == ["decision"]

    monkeypatch.setenv("FAKE_CLAUDE_MODE", "clean")
    result = summary.summarize("text", "title", "claude:fable", claude_bin=str(binary))
    assert len(result["ko"]["decisions"]) == 5 and len(result["ko"]["decisions"][0]) == 400
    assert len(result["ko"]["actions"]) == 7 and result["ko"]["points"] == ["valid"]


@pytest.mark.parametrize("mode", ["error", "exit", "empty"])
def test_summarize_failure_modes(tmp_path, monkeypatch, mode):
    binary = _fake_claude(tmp_path)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", mode)
    with pytest.raises(RuntimeError):
        summary.summarize("private transcript", "title", "claude:haiku", claude_bin=str(binary))


def test_summarize_timeout_and_missing_binary(tmp_path, monkeypatch):
    binary = _fake_claude(tmp_path)
    monkeypatch.setenv("FAKE_CLAUDE_MODE", "hang")
    with pytest.raises(RuntimeError, match="시간.*초과|timed out"):
        summary.summarize("text", "title", "claude:haiku", timeout=0.05, claude_bin=str(binary))
    with pytest.raises(RuntimeError, match="찾지 못했|not found"):
        summary.summarize("text", "title", "claude:haiku", claude_bin=str(tmp_path / "missing"))


def test_summarize_input_is_capped(tmp_path, monkeypatch):
    binary = _fake_claude(tmp_path)
    dump = tmp_path / "dump.json"
    monkeypatch.setenv("FAKE_CLAUDE_DUMP", str(dump))
    summary.summarize("x" * 400100, "title", "claude:haiku", claude_bin=str(binary))
    received = json.loads(dump.read_text(encoding="utf-8"))
    assert received["stdin_len"] == len("Meeting title: title\n\n") + 400000


def _sample_summary():
    return {
        "ko": {"decisions": ["결정"], "actions": [], "points": ["요점"]},
        "en": {"decisions": ["Decision"], "actions": [], "points": ["Point"]},
        "engine": "claude:haiku", "cost_usd": 0.1, "sec": 1.0,
    }


def test_format_text_language_order_empty_lists_and_failed_values():
    ko = summary.format_text(_sample_summary(), "ko")
    en = summary.format_text(_sample_summary(), "en")
    assert ko.startswith("요약\n") and ko.index("Summary") > ko.index("요약")
    assert en.startswith("Summary\n") and en.index("요약") > en.index("Summary")
    assert "[할 일]\n- 없음" in ko and "[Action items]\n- None" in ko
    empty = {"ko": {kind: [] for kind in ("decisions", "actions", "points")},
             "en": {kind: [] for kind in ("decisions", "actions", "points")}}
    assert summary.format_text(empty, "ko").count("- 없음") == 3
    assert summary.format_text(empty, "ko").count("- None") == 3
    assert summary.format_text(None, "ko") == ""
    assert summary.format_text({}, "ko") == ""
    assert summary.format_text({"error": "failed"}, "ko") == ""
    assert summary.format_text({"skipped": "short"}, "ko") == ""


def test_system_prompt_and_shared_glossary_helper():
    prompt = summary.system_prompt(["Product [keep]"])
    assert "Do not invent anything" in prompt
    assert "at most 5 decisions, 7 actions, 7 points" in prompt
    assert prompt.endswith("Product [keep]")
    rows = [
        {"en": "Product", "ko": "프로덕트", "no_translate": True},
        {"en": "Metric", "ko": "지표"},
        {"en": "Solo", "ko": ""},
        {"en": "", "ko": "단독"},
    ]
    assert claudecli.glossary_lines(rows) == [
        "Product [keep] (Korean speakers say: 프로덕트)",
        "Metric = 지표", "Solo [keep]", "단독",
    ]
