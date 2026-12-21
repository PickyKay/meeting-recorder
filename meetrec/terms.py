"""실시간 전사와 번역에 같이 쓰는 용어표."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Callable


_CACHE: dict[Path, tuple[int, int, list[dict]]] = {}


def _split(value: str) -> list[str]:
    return [part.strip() for part in (value or "").split("|") if part.strip()]


def load(path: str | Path) -> list[dict]:
    """용어 CSV를 읽는다. 파일이 바뀌 때만 다시 읽는다."""
    path = Path(path).expanduser()
    try:
        stat = path.stat()
    except (FileNotFoundError, OSError):
        _CACHE.pop(path, None)
        return []
    signature = (stat.st_mtime_ns, stat.st_size)
    cached = _CACHE.get(path)
    if cached and cached[:2] == signature:
        return cached[2]

    rows: list[dict] = []
    try:
        with path.open(encoding="utf-8-sig", newline="") as f:
            for raw in csv.DictReader(f):
                normalized = {str(key).strip().lower(): str(value or "").strip()
                              for key, value in raw.items() if key is not None and not isinstance(value, list)}
                en, ko = normalized.get("en", ""), normalized.get("ko", "")
                if not en and not ko:
                    continue
                aliases = _split(normalized.get("aliases", ""))
                aliases.extend(x for x in _split(normalized.get("old_names", "")) if x not in aliases)
                rows.append({
                    "en": en,
                    "ko": ko,
                    "aliases": aliases,
                    "heard": _split(normalized.get("heard", "")),
                    "no_translate": normalized.get("no_translate", "").lower() == "y",
                    "guess": normalized.get("guess", "").lower() == "y",
                    "kind": normalized.get("kind", ""),
                    "note": normalized.get("note", ""),
                })
    except (OSError, csv.Error, UnicodeError):
        return []
    _CACHE[path] = (*signature, rows)
    return rows


def hint(terms: list[dict], lang: str, count_tokens: Callable[[str], int], budget: int = 180) -> str:
    """용어표 순서대로 Whisper 힌트를 만든다."""
    forms: list[str] = []
    for term in terms:
        form = term.get("ko") if lang == "ko" else term.get("en")
        if not form:
            continue
        candidate = ", ".join([*forms, form])
        if count_tokens(candidate) > budget:
            break
        forms.append(form)
    return ", ".join(forms)


def _is_acronym(form: str) -> bool:
    return bool(re.fullmatch(r"[A-Z]{1,5}", form))


def _ascii(form: str) -> bool:
    return form.isascii()


def _pattern(form: str, kind: str = "") -> re.Pattern:
    flags = 0 if _is_acronym(form) else re.IGNORECASE
    if _ascii(form) and form and (form[0].isalnum() or form[-1].isalnum()):
        escaped = re.escape(form)
        left = r"(?<![A-Za-z0-9_])" if form[0].isalnum() else ""
        right = r"(?![A-Za-z0-9_])" if form[-1].isalnum() else ""
        escaped = left + escaped + right
    elif not _ascii(form):
        escaped = r"\s*".join(re.escape(char) for char in form if not char.isspace())
        escaped = r"(?<![가-힣])" + escaped
        if kind == "person":
            escaped += r"(?=$|[^가-힣]|[님씨이가은는을를도와과랑의에께한야아하만까부처보라나])"
    else:
        escaped = re.escape(form)
    return re.compile(escaped, flags)


def fix(text: str, terms: list[dict], lang: str) -> str:
    """잘못 인식된 표기를 현재 용어로 고친다."""
    replacements: list[tuple[str, str, str]] = []
    for term in terms:
        target = term.get("ko") if lang == "ko" and term.get("ko") else term.get("en")
        if not target:
            continue
        replacements.extend((heard, target, term.get("kind", ""))
                            for heard in term.get("heard", []) if heard)
    for heard, target, kind in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
        text = _pattern(heard, kind).sub(lambda _match, value=target: value, text)
    return text


def glossary(text: str, terms: list[dict], src_lang: str) -> list[tuple[str, str]]:
    """문장에 나온 용어의 (원문, 번역) 참고표를 만든다."""
    found: list[tuple[str, str]] = []
    seen: set[tuple[str, bool]] = set()
    for term in terms:
        en, ko = term.get("en", ""), term.get("ko", "")
        if src_lang == "ko":
            target = en or ko
        elif term.get("no_translate") or term.get("guess"):
            target = en
        elif ko:
            target = ko
        else:
            continue
        if not target:
            continue
        forms = [en, ko, *term.get("aliases", [])]
        for form in forms:
            if not form:
                continue
            match = _pattern(form, term.get("kind", "")).search(text)
            if not match:
                continue
            source = match.group(0)
            key = (source if _is_acronym(form) else source.casefold(), _ascii(form))
            if key in seen:
                continue
            seen.add(key)
            found.append((source, target))
    found.sort(key=lambda item: len(item[0]), reverse=True)
    return found
