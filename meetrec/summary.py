"""전사문을 Claude Code CLI로 짧게 요약하고 한·영 블록으로 만든다."""

from __future__ import annotations

import json
import subprocess
import tempfile
import time

from . import claudecli, i18n, proc

ENGINES = ("off", "claude:haiku", "claude:sonnet", "claude:fable")
_LIMITS = {"decisions": 5, "actions": 7, "points": 7}
_I_KO = "제가"  # i18n: keep
_UNKNOWN_KO = "발언자 미상"  # i18n: keep
_SCHEMA = {
    "type": "object",
    "properties": {
        f"{kind}_{lang}": {"type": "array", "items": {"type": "string"}}
        for lang in ("ko", "en") for kind in _LIMITS
    },
    "required": [f"{kind}_{lang}" for lang in ("ko", "en") for kind in _LIMITS],
    "additionalProperties": False,
}


def system_prompt(glossary_lines=()) -> str:
    """요약 요청용 고정 지침. 용어표만 입력에 따라 붙인다."""
    prompt = (
        "You write the summary that goes on top of a meeting transcript.\n"
        "The user message is a meeting transcript produced by speech recognition: it has timestamps, may mix Korean "
        "and English, has no speaker names, and contains recognition errors and garbled lines. Ignore lines that are "
        "clearly garbage.\n"
        "Write for someone who missed the meeting. Be specific (who, what, by when, numbers). Do not invent anything "
        "that is not supported by the transcript; if something is unclear, leave it out. Use the glossary spelling for "
        "names and terms.\n"
        "Return three lists, each in Korean and in English (the English is a faithful translation of the Korean, same "
        "items, same order):\n"
        "- decisions: what was decided or agreed, including a plan or instruction that the group accepted without "
        "objection (empty list if none). An idea that was still being debated is not a decision: put it in points, "
        "worded as a proposal.\n"
        "- actions: every task someone took on or was asked to do, as \"owner: task (deadline)\"\n"
        "- points: the main topics and important facts, most important first\n"
        "There are no speaker labels. Name a person as the owner or source only when the transcript itself names that "
        f"person for it; when the speaker just says \"I\" / \"{_I_KO}\", write the owner as \"{_UNKNOWN_KO}\" (Korean) / "
        "\"Speaker unknown\" (English). Never guess who is speaking.\n"
        "Copy names, dates and numbers exactly as said. If a name or term is garbled, describe it generically instead "
        "of guessing.\n"
        "Write names in the Korean lists with the glossary's Korean spelling and in the English lists in Latin letters "
        "only.\n"
        "Keep it short but complete: at most 5 decisions, 7 actions, 7 points; one sentence each. Korean in plain "
        "written style."
    )
    lines = [str(line) for line in glossary_lines if str(line)]
    if lines:
        prompt += "\nGlossary (English = Korean). Entries marked [keep] stay in Latin letters:\n" + "\n".join(lines)
    return prompt


def _first_object(text: str) -> dict | None:
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _clean(data: dict) -> dict:
    result = {"ko": {}, "en": {}}
    for lang in ("ko", "en"):
        for kind, limit in _LIMITS.items():
            value = data.get(f"{kind}_{lang}")
            if not isinstance(value, list):
                value = []
            result[lang][kind] = [item.strip()[:400] for item in value
                                  if isinstance(item, str) and item.strip()][:limit]
    return result


def summarize(transcript_text, title, engine, glossary_lines=(), timeout=240.0, claude_bin="") -> dict:
    """전사문 글자만 Claude에 보내 구조화된 한·영 요약을 돌려준다."""
    binary = claudecli.find(claude_bin)
    if not binary:
        raise RuntimeError(i18n.t("claude 명령을 찾지 못했어요", "claude command not found"))
    if engine not in ENGINES or not engine.startswith("claude:"):
        raise RuntimeError(i18n.t("요약 엔진 설정이 올바르지 않아요", "Summary engine setting is invalid"))
    model = engine.split(":", 1)[1]
    command = [
        binary, "-p", "--model", model, "--tools", "", "--setting-sources", "", "--strict-mcp-config",
        "--disable-slash-commands", "--no-session-persistence", "--output-format", "json",
        "--json-schema", json.dumps(_SCHEMA, ensure_ascii=False, separators=(",", ":")),
        "--system-prompt", system_prompt(glossary_lines),
    ]
    stdin = f"Meeting title: {title}\n\n{str(transcript_text)[:400000]}"  # i18n: keep
    started = time.monotonic()
    try:
        with tempfile.TemporaryDirectory(prefix="meetrec-summary-") as temp_dir:
            completed = proc.run(
                command, input=stdin, cwd=temp_dir, env=claudecli.child_env(), timeout=float(timeout),
            )
    except proc.Cancelled:
        raise
    except subprocess.TimeoutExpired:
        raise RuntimeError(i18n.t("요약 시간이 초과됐어요", "Summary timed out")) from None
    except Exception:
        raise RuntimeError(i18n.t("요약 명령을 실행하지 못했어요", "Could not run summary command")) from None
    if completed.returncode != 0:
        raise RuntimeError(i18n.t("요약 명령이 실패했어요", "Summary command failed"))
    try:
        outer = json.loads(completed.stdout)
    except (TypeError, json.JSONDecodeError):
        raise RuntimeError(i18n.t("요약 응답을 읽지 못했어요", "Could not read summary response")) from None
    if not isinstance(outer, dict) or outer.get("is_error") is True:
        raise RuntimeError(i18n.t("Claude가 요약에 실패했어요", "Claude failed to summarize"))
    structured = outer.get("structured_output")
    if not isinstance(structured, dict):
        structured = _first_object(outer.get("result") if isinstance(outer.get("result"), str) else "")
    cleaned = _clean(structured or {})
    if not any(cleaned[lang][kind] for lang in ("ko", "en") for kind in _LIMITS):
        raise RuntimeError(i18n.t("요약 내용이 비어 있어요", "Summary is empty"))
    try:
        cost = float(outer.get("total_cost_usd") or 0.0)
    except (TypeError, ValueError):
        cost = 0.0
    return {**cleaned, "engine": engine, "cost_usd": cost, "sec": time.monotonic() - started}


def _block(data: dict, lang: str) -> str:
    if lang == "ko":
        labels = ("요약", "결정", "할 일", "주요 내용", "없음")  # i18n: keep
        note = "※ AI가 만든 요약이에요. 받아쓰기가 틀린 곳은 요약도 틀릴 수 있어요."  # i18n: keep
    else:
        labels = ("Summary", "Decisions", "Action items", "Key points", "None")
        note = "※ AI-generated summary. It can be wrong where the transcript is wrong."
    lines = [labels[0]]
    for index, kind in enumerate(_LIMITS, start=1):
        lines.append(f"[{labels[index]}]")
        items = data.get(kind) if isinstance(data, dict) else None
        clean_items = [item for item in items if isinstance(item, str)] if isinstance(items, list) else []
        if clean_items:
            lines.extend(f"- {item}" for item in clean_items)
        else:
            lines.append(f"- {labels[4]}")
    lines.append(note)
    return "\n".join(lines)


def format_text(summary: dict, ui_lang: str) -> str:
    """UI 언어 블록을 먼저 둔 한·영 요약 텍스트."""
    if not isinstance(summary, dict) or summary.get("error") or summary.get("skipped"):
        return ""
    if not isinstance(summary.get("ko"), dict) or not isinstance(summary.get("en"), dict):
        return ""
    first = "en" if ui_lang == "en" else "ko"
    other = "ko" if first == "en" else "en"
    return f"{_block(summary[first], first)}\n\n{_block(summary[other], other)}"
