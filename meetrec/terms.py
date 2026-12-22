"""실시간 전사와 번역에 같이 쓰는 용어표."""

from __future__ import annotations

import csv
import re
from pathlib import Path
from typing import Callable, Iterable


_CACHE: dict[Path, tuple[int, int, list[dict]]] = {}


def _split(value: str) -> list[str]:
    return [part.strip() for part in (value or "").split("|") if part.strip()]


def _number(value: str) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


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
                    "freq": _number(normalized.get("freq", "")),
                })
    except (OSError, csv.Error, UnicodeError):
        return []
    _CACHE[path] = (*signature, rows)
    return rows


def hint_form(term: dict, lang: str) -> str:
    """힌트에 넣을 표기. 한국어로 말해도 서비스·브랜드 이름은 영어 표기로 적히게 한다 (사람 이름만 한국어 표기)."""
    en, ko = term.get("en", ""), term.get("ko", "")
    if lang == "ko" and term.get("kind") == "person":
        return ko or en
    return en or ko


def hint(terms: list[dict], lang: str, count_tokens: Callable[[str], int], budget: int = 180,
         boost: Iterable[str] = ()) -> str:
    """Whisper 힌트에 넣을 용어를 고른다: boost(참석자·방금 나온 말) → 자주 쓰는 것(freq) → 표 순서.

    토큰 한도(budget) 안에 드는 만큼만 넣는다. 한도를 넘는 긴 용어는 건너뛰고 다음 것을 넣어 본다.
    """
    boosted = {_fold(name) for name in boost if name}
    ranked = sorted(
        enumerate(terms),
        key=lambda item: (0 if _boosted(item[1], boosted) else 1, -float(item[1].get("freq") or 0), item[0]),
    )
    forms: list[str] = []
    seen: set[str] = set()
    used = 0
    for _index, term in ranked:
        form = hint_form(term, lang)
        if not form or _fold(form) in seen:
            continue
        cost = count_tokens((", " if forms else "") + form)
        if used + cost > budget:
            if budget - used < 3:
                break
            continue
        forms.append(form)
        seen.add(_fold(form))
        used += cost
    return ", ".join(forms)


def _fold(text: str) -> str:
    return "".join(ch for ch in text.casefold() if ch.isalnum())


def _boosted(term: dict, boosted: set[str]) -> bool:
    if not boosted:
        return False
    return any(_fold(form) in boosted for form in (term.get("en", ""), term.get("ko", ""), *term.get("aliases", [])) if form)


def mentioned(text: str, terms: list[dict]) -> list[str]:
    """문장에 나온 용어의 대표 이름(en, 없으면 ko). 다음 힌트에서 먼저 넣을 때 쓴다."""
    out: list[str] = []
    for term in terms:
        for form in (term.get("en", ""), term.get("ko", ""), *term.get("aliases", [])):
            if form and _pattern(form, term.get("kind", "")).search(text):
                out.append(term.get("en") or term.get("ko"))
                break
    return out


def _is_acronym(form: str) -> bool:
    return bool(re.fullmatch(r"[A-Z]{1,5}", form))


def _ascii(form: str) -> bool:
    return form.isascii()


def _pattern(form: str, kind: str = "", strict_case: bool = False) -> re.Pattern:
    # strict_case: 대문자가 든 영어 표기는 대소문자까지 같을 때만 (Acne는 고치고 acne는 두기)
    exact_case = _is_acronym(form) or (strict_case and _ascii(form) and form != form.lower())
    flags = 0 if exact_case else re.IGNORECASE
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
    """잘못 인식된 표기(heard)를 용어표의 이름으로 고친다.

    한글로 잘못 적힌 것은 한국어 이름으로(없으면 영어 이름), 영어로 잘못 적힌 것은 영어 이름으로 고친다.
    heard 칸에 `ko:Shift`처럼 쓰면 한국어 문장에서만(`en:`은 영어 문장에서만) 고친다.
    한두 글자 영어 표기(`ko:K`)는 뒤에 님·가·는 같은 말이 붙을 때만 고친다 (K뷰티의 K는 두기).
    """
    replacements: list[tuple[str, str, str]] = []
    for term in terms:
        en, ko = term.get("en", ""), term.get("ko", "")
        for heard in term.get("heard", []):
            only, _, rest = heard.partition(":")
            if only in ("ko", "en") and rest:
                if only != lang:
                    continue
                heard = rest
            target = (en or ko) if _ascii(heard) else (ko or en)
            if heard and target:
                replacements.append((heard, target, term.get("kind", "")))
    for heard, target, kind in sorted(replacements, key=lambda item: len(item[0]), reverse=True):
        pattern = _pattern(heard, kind, strict_case=True)
        if _ascii(heard) and len(heard) <= 2:
            pattern = re.compile(r"(?<![.&/-])" + pattern.pattern + r"(?=\s?[님씨]|[가은는을를도와과랑의에께한])", pattern.flags)
        text = pattern.sub(lambda _match, value=target: value, text)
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


# ---------------------------------------------------------------- 소리가 비슷한 표기 바로잡기
# 받아쓰기가 고유명사를 비슷한 소리의 다른 글자로 적는 일이 잦다 (애크미 → 에크미, Sujin → Su-jin).
# 용어표의 이름과 자모(한글)·철자(영어)가 조금만 다른 말을 찾아 표의 이름으로 바꾼다. 맥 안에서 바로 끝난다.

_CHO = "ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ"
_JUNG = "ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ"
# 받침은 소리 나는 대로 7가지로 줄이고 첫소리와 구별되게 영어 대문자로 적는다
_JONG = ["", "K", "K", "K", "N", "N", "N", "T", "L", "K", "M", "L", "L", "L", "P", "L", "M", "P", "P",
         "T", "T", "G", "T", "T", "K", "T", "P", "T"]
_NEAR = [set(group) for group in (
    "ㄱㅋㄲ", "ㄷㅌㄸ", "ㅂㅍㅃ", "ㅈㅊㅉ", "ㅅㅆ", "ㅂㅍㅎ", "ㅇㅎ",  # 첫소리: 예사·거센·된소리, 외래어 f(ㅍ/ㅎ), 약한 ㅎ
    "ㅐㅔㅒㅖ", "ㅓㅗ", "ㅡㅜ", "ㅏㅓ", "ㅚㅙㅞ", "ㅕㅛ", "ㅣㅟ", "ㅣㅔ",   # 홀소리
    "NGM", "KTP",                                        # 받침
)]
_SOFT = set("ㅇㅡKTPNGML")  # 넣거나 빠져도 소리가 거의 같은 것: 소리 없는 ㅇ, ㅡ, 받침
_PARTICLE_START = set("님씨이가은는을를도와과랑의에께한야아하만까부처보라나로으")
# 영어 문장 맨 앞에 흔히 오는 말: 이름으로 보지 않는다
_COMMON_FIRST = frozenset("""the this that these those there here we i it he she they you and but so then also please
thanks thank okay ok yes no let lets what when where why how who which can could would should will do does did is are
was were have has had for in on at to from with if as because maybe sure right well great good hello hi sorry actually
basically today tomorrow yesterday next last our my your their his her its one two three all some any each every just
still now not never always after before since while once first second finally anyway honestly again shift later""".split())
_NEAR_FIRST = {"c": "ck", "k": "kc"}
_LATIN_WORD = re.compile(r"[A-Za-z0-9]+(?:[.&-][A-Za-z0-9]+)*\.?")


def _jamo(text: str) -> str:
    out: list[str] = []
    for ch in text:
        code = ord(ch) - 0xAC00
        if 0 <= code < 11172:
            out.append(_CHO[code // 588])
            out.append(_JUNG[(code % 588) // 28])
            if code % 28:
                out.append(_JONG[code % 28])
        elif ch.isalnum():
            out.append(ch.lower())
    return "".join(out)


def _sub_cost(a: str, b: str) -> float:
    if a == b:
        return 0.0
    return 0.35 if any(a in group and b in group for group in _NEAR) else 1.0


def _gap_cost(ch: str) -> float:
    return 0.5 if ch in _SOFT else 1.0


def _distance(a: str, b: str, limit: float, weighted: bool) -> float:
    """편집 거리. limit를 넘으면 바로 그만둔다. weighted면 소리가 비슷한 자모는 덜 센다."""
    if abs(len(a) - len(b)) > limit * 2 + 1:
        return limit + 1
    prev = [0.0]
    for ch in b:
        prev.append(prev[-1] + (_gap_cost(ch) if weighted else 1.0))
    for i, ca in enumerate(a, 1):
        cur = [prev[0] + (_gap_cost(ca) if weighted else 1.0)]
        best = cur[0]
        for j, cb in enumerate(b, 1):
            cost = min(
                prev[j] + (_gap_cost(ca) if weighted else 1.0),
                cur[j - 1] + (_gap_cost(cb) if weighted else 1.0),
                prev[j - 1] + (_sub_cost(ca, cb) if weighted else float(ca != cb)),
            )
            cur.append(cost)
            best = min(best, cost)
        if best > limit:
            return limit + 1
        prev = cur
    return prev[-1]


def _hangul_limit(length: int) -> float:
    """용어의 자모 수에 따라 허용하는 차이. 짧은 이름은 소리가 거의 같을 때만 (세 글자 이름과 '세포가' 같은 평범한 말은 한 자모만 달라도 바꾸지 않는다)."""
    if length < 6:
        return -1.0
    if length <= 6:
        return 0.5
    if length <= 9:
        return 0.7   # 소리가 닮은 자모 두 개까지. 다른 자모 하나가 통째로 다르면 다른 말로 본다 (올리브유 ≠ 올리브영 같은 경우)
    if length <= 13:
        return 1.2
    return 1.7


def _latin_limit(length: int) -> int:
    if length < 5:
        return -1
    if length <= 7:
        return 1
    if length <= 12:
        return 2
    return 3


_INDEX: dict[int, tuple[list[dict], dict]] = {}


def _index(terms: list[dict]) -> dict:
    cached = _INDEX.get(id(terms))
    if cached and cached[0] is terms:
        return cached[1]
    hangul: dict[str, list[tuple[str, int, str, str, int]]] = {}   # 첫소리 → [(자모, 음절 수, 바꿀 이름, 종류, 용어 번호)]
    latin: dict[str, list[tuple[str, str, int]]] = {}              # 첫 글자 → [(철자, 바꿀 이름, 용어 번호)]
    exact_h: set[str] = set()
    exact_l: dict[str, tuple[str, int]] = {}   # 붙여 쓴 철자 → (대표 이름, 용어 번호)
    surface_l: set[str] = set()                # 표에 적힌 그대로(소문자)
    for number, term in enumerate(terms):
        en, ko, kind = term.get("en", ""), term.get("ko", ""), term.get("kind", "")
        for form in (ko, *term.get("aliases", [])):
            if not form or _ascii(form):
                continue
            key = _jamo(form)
            syllables = sum(1 for ch in form if not ch.isspace())
            exact_h.add(key)
            if key and (_hangul_limit(len(key)) >= 0 or (kind == "person" and len(key) >= 4)):
                # 바꿀 이름은 비슷했던 그 표기 그대로 (에크미빌 → 애크미빌. 말하지 않은 숫자를 붙이지 않는다)
                hangul.setdefault(key[0], []).append((key, syllables, form, kind, number))
        for form in (en, *term.get("aliases", [])):
            if not form or not _ascii(form):
                continue
            key = _fold(form)
            exact_l.setdefault(key, (en or form, number))
            surface_l.add(form.casefold())
            if key and not _is_acronym(form) and _latin_limit(len(key)) >= 0:
                latin.setdefault(key[0], []).append((key, form, number))
    built = {"hangul": hangul, "latin": latin, "exact_h": exact_h, "exact_l": exact_l, "surface_l": surface_l}
    _INDEX.clear()
    _INDEX[id(terms)] = (terms, built)
    return built


def _near_initials(ch: str) -> set[str]:
    out = {ch}
    for group in _NEAR:
        if ch in group:
            out |= group
    return out


# 후보 한 건: (다른 정도 0~1, 시작, 끝, 바꿀 이름, 용어 번호, 비교한 글자열, 글자 종류)
def _hangul_candidates(text: str, index: dict) -> list[tuple]:
    found: list[tuple] = []
    n = len(text)
    for start in range(n):
        ch = text[start]
        if not ("가" <= ch <= "힣") or (start and ("가" <= text[start - 1] <= "힣")):
            continue  # 낱말 첫 글자에서만 시작
        # 여기서 시작하는 글자열: 빈칸 하나는 건너뛰고 한글·숫자·영문을 최대 12자까지
        spans: list[int] = []
        pos = start
        while pos < n and len(spans) < 12:
            c = text[pos]
            if ("가" <= c <= "힣") or c.isalnum():
                spans.append(pos)
                pos += 1
            elif c == " " and pos + 1 < n and (("가" <= text[pos + 1] <= "힣") or text[pos + 1].isalnum()):
                pos += 1
            else:
                break
        first = _jamo(ch)[0]
        for initial in _near_initials(first):
            for key, syllables, target, kind, number in index["hangul"].get(initial, ()):
                limit = max(_hangul_limit(len(key)), 0.5)  # 짧은 사람 이름(민수·태호)은 님·씨가 붙을 때만 아래에서 통과
                for length in (syllables, syllables - 1, syllables + 1):
                    if length < 2 or length > len(spans):
                        continue
                    end = spans[length - 1] + 1
                    candidate = _jamo(text[start:end])
                    if candidate in index["exact_h"]:
                        break  # 이미 표에 있는 이름 그대로: 건드리지 않는다
                    after = text[end] if end < n else ""
                    if "가" <= after <= "힣" and after not in _PARTICLE_START:
                        continue  # 더 긴 낱말의 앞부분
                    if kind == "person" and syllables <= 2:
                        # 두 글자 이름은 평범한 말과 헷갈린다(수집 ↔ 수진). 뒤에 님·씨가 붙을 때만 이름으로 본다.
                        if text[end:end + 2].lstrip()[:1] not in ("님", "씨"):
                            continue
                    dist = _distance(candidate, key, limit + 0.6, weighted=True)
                    if dist <= limit + 0.6:  # 한도를 조금 넘는 것도 모아 둔다: 비슷한 이름이 둘인지 보려고
                        found.append((dist / max(len(key), 1), start, end, target, number, candidate, "h", dist <= limit))
    return found


def _latin_candidates(text: str, index: dict, lang: str) -> list[tuple]:
    found: list[tuple] = []
    words = [(m.start(), m.end(), m.group(0).rstrip(".")) for m in _LATIN_WORD.finditer(text)]
    for i, (start, _end, word) in enumerate(words):
        if not word[0].isalpha():
            continue  # 이름은 글자로 시작한다 (숫자는 뒤에만 붙는다: Acmeville 24)
        for count in (1, 2, 3):
            group = words[i:i + count]
            if len(group) < count:
                break
            if any(text[a[0] + len(a[2]):b[0]].strip(" -.") for a, b in zip(group, group[1:])):
                break  # 사이에 다른 글자가 있으면 한 이름이 아니다
            end = group[-1][0] + len(group[-1][2])
            raw = [g[2] for g in group]
            surface = text[start:end]
            key = _fold(surface)
            if not key:
                continue
            namelike = all(any(c.isupper() for c in w) or w[0].isdigit() for w in raw)
            if count > 1 and not namelike:
                continue  # 여러 낱말을 한 이름으로 볼 때는 모두 이름처럼 생겨야 한다 (Just in ≠ Justin)
            if key in index["exact_l"]:
                # 철자는 같고 띄어쓰기·붙임표만 다르면 대표 이름으로 (Su-jin → Sujin, S-KU → SKU)
                if surface.casefold() not in index["surface_l"] and len(key) >= 4 and namelike:
                    target, number = index["exact_l"][key]
                    found.append((0.0, start, end, target, number, key, "l", True))
                continue
            if lang != "ko":
                # 영어 문장: 대문자가 든 말만 이름으로 본다. 문장 맨 앞의 흔한 말(The, We, Shift…)은 뺀다.
                if not namelike:
                    continue
                before = text[:start].rstrip()
                if count == 1 and (not before or before[-1] in ".?!") and key in _COMMON_FIRST:
                    continue
            limit = _latin_limit(len(key))
            for first in _NEAR_FIRST.get(key[0], key[0]):
                for form, target, number in index["latin"].get(first, ()):
                    form_limit = min(limit, _latin_limit(len(form)))
                    if form_limit < 0:
                        continue
                    dist = _distance(key, form, form_limit, weighted=False)
                    if dist <= form_limit:
                        found.append((dist / max(len(form), 1), start, end, target, number, key, "l", True))
    return found


def _latin_rival(key: str, number: int, index: dict) -> bool:
    """철자가 비슷한 다른 이름이 표에 또 있는지 (첫 글자가 달라도: Minjin ↔ Minjun, Eunjin)."""
    limit = _latin_limit(len(key)) + 1
    for forms in index["latin"].values():
        for form, _target, other in forms:
            if other != number and abs(len(form) - len(key)) <= limit and _distance(key, form, limit, weighted=False) <= limit:
                return True
    return False


def correct(text: str, terms: list[dict], lang: str) -> str:
    """용어표의 이름과 소리·철자가 조금 다른 말을 표의 이름으로 바꾼다. 이미 맞는 말과 평범한 말은 그대로 둔다.

    비슷한 이름이 표에 둘 이상이면 글자만으로는 고를 수 없으므로 바꾸지 않는다.
    """
    if not text or not terms:
        return text
    index = _index(terms)
    found = _hangul_candidates(text, index) + _latin_candidates(text, index, lang)
    if not found:
        return text
    found.sort(key=lambda item: (item[0], -(item[2] - item[1])))  # 가장 비슷한 것, 그다음 긴 것부터
    taken: list[tuple[int, int, str]] = []
    for score, start, end, target, number, key, script, ok in found:
        if not ok or any(start < e and s < end for s, e, _ in taken):
            continue
        if script == "l":
            ambiguous = score > 0 and terms[number].get("kind") == "person" and _latin_rival(key, number, index)
        else:
            ambiguous = any(o[4] != number and o[1] < end and start < o[2] and o[0] <= score + 0.08 for o in found)
        taken.append((start, end, text[start:end] if ambiguous else target))
    for start, end, target in sorted(taken, reverse=True):
        if text[start:end] != target:
            text = text[:start] + target + text[end:]
    return text


# ---------------------------------------------------------------- 소리 뼈대로 후보 찾기
# 표의 이름이 많으면 힌트(약 50개)에 다 못 넣는다. 받아쓴 글에서 표의 이름과 '닿소리 뼈대'가 같은 말을 찾아,
# 그 이름들을 힌트 앞에 넣고 같은 소리를 한 번 더 받아쓰게 한다. 글자가 아니라 소리로 다시 판단하게 하는 것.

_SK_DIGRAPH = (("ph", "p"), ("ck", "k"), ("sh", "s"), ("ch", "s"), ("th", "t"), ("zh", "s"), ("qu", "k"), ("x", "ks"))
_SK_LATIN = {**dict.fromkeys("bpfv", "p"), **dict.fromkeys("dt", "t"), **dict.fromkeys("gkqc", "k"),
             **dict.fromkeys("jzs", "s"), **dict.fromkeys("lr", "l"), "m": "m", "n": "n"}
_SK_JAMO = {**dict.fromkeys("ㄱㅋㄲK", "k"), **dict.fromkeys("ㄴNG", "n"), **dict.fromkeys("ㄷㅌㄸT", "t"),
            **dict.fromkeys("ㄹL", "l"), **dict.fromkeys("ㅁM", "m"), **dict.fromkeys("ㅂㅍㅃP", "p"),
            **dict.fromkeys("ㅅㅆㅈㅉㅊ", "s")}


def skeleton(text: str) -> str:
    """닿소리 뼈대: 홀소리와 h·w·y는 버리고, 비슷한 닿소리는 하나로 본다 (Taeho·Tayo·태호 → t)."""
    out: list[str] = []
    if _ascii(text):
        word = "".join(ch for ch in text.lower() if ch.isalpha())
        for pair, single in _SK_DIGRAPH:
            word = word.replace(pair, single)
        for i, ch in enumerate(word):
            code = "s" if ch == "c" and word[i + 1:i + 2] in ("e", "i", "y") else _SK_LATIN.get(ch, "")
            if code and (not out or out[-1] != code):
                out.append(code)
    else:
        for ch in _jamo(text):
            code = _SK_JAMO.get(ch, "") if not ch.isascii() or ch.isupper() else _SK_LATIN.get(ch, "")
            if code and (not out or out[-1] != code):
                out.append(code)
    return "".join(out)


_SKELETONS: dict[int, tuple[list[dict], dict[str, list[int]]]] = {}


def _skeleton_index(terms: list[dict]) -> dict[str, list[int]]:
    cached = _SKELETONS.get(id(terms))
    if cached and cached[0] is terms:
        return cached[1]
    table: dict[str, list[int]] = {}
    for number, term in enumerate(terms):
        for form in {term.get("en", ""), term.get("ko", ""), *term.get("aliases", [])}:
            key = skeleton(form) if form and not _is_acronym(form) else ""
            if len(key) >= 2 and number not in table.setdefault(key, []):
                table[key].append(number)
    _SKELETONS.clear()
    _SKELETONS[id(terms)] = (terms, table)
    return table


_KO_TAIL = re.compile(r"(이라고|라고|입니다|이에요|예요|한테|에게|에서|으로|이랑|까지|부터|처럼|보다|이나|님이|님은|님께|님|씨|은|는|이|가|을|를|도|와|과|랑|의|에|로|나)$")


def _syllable_count(text: str) -> int:
    if _ascii(text):
        return max(1, len(re.findall(r"[aeiouy]+", text.lower())))
    return sum(1 for ch in text if "가" <= ch <= "힣")


def candidates(text: str, terms: list[dict], lang: str, skip: Iterable[str] = (), limit: int = 6) -> list[str]:
    """받아쓴 글에 든 말과 소리 뼈대가 같은 표의 이름(en, 없으면 ko). 이미 맞게 적힌 이름과 skip(힌트에 넣었던 것)은 뺀다.

    평범한 말이 걸리지 않게: 영어는 이름처럼 생긴 말(대문자), 한국어는 님·씨가 붙은 말이거나 뼈대가 긴 말만 본다.
    """
    if not text or not terms:
        return []
    table = _skeleton_index(terms)
    skipped = {_fold(name) for name in skip}
    spans: list[tuple[str, int]] = []   # (말, 필요한 뼈대 길이)
    words = [w.rstrip(".") for w in _LATIN_WORD.findall(text)]
    for i, word in enumerate(words):
        if any(c.isupper() for c in word) and _fold(word) not in _COMMON_FIRST and (not word.isupper() or len(word) > 5):
            spans.append((word, 2))
        for count in (2, 3):  # 여러 낱말로 잘못 적힌 이름 (all of Young ← Olive Young)
            group = words[i:i + count]
            if len(group) == count and any(w[:1].isupper() for w in group[1:]):
                spans.append((" ".join(group), 3))
    for match in re.finditer(r"(?<![가-힣A-Za-z0-9])[가-힣]{2,9}", text):
        word = match.group(0)
        honorific = bool(re.search(r"(님|씨)(이|은|는|께|한테|도|의|을|를|과|와|랑|에게)?$", word)) \
            or text[match.end():match.end() + 2].lstrip()[:1] in ("님", "씨")
        stem = _KO_TAIL.sub("", word)
        for piece in {word, stem}:
            if len(piece) >= 2:
                spans.append((piece, 2 if honorific else 4))
    scores: dict[int, float] = {}
    known = _index(terms)
    for word, need in spans:
        if (_fold(word) in known["exact_l"]) if _ascii(word) else (_jamo(word) in known["exact_h"]):
            continue  # 이미 표의 이름 그대로인 말: 다른 이름 후보를 찾지 않는다 (민수 ≠ Mason)
        key = skeleton(word)
        if len(key) < need:
            continue
        for number in table.get(key, ()):
            term = terms[number]
            forms = [form for form in (term.get("en", ""), term.get("ko", ""), *term.get("aliases", [])) if form]
            if not any(abs(_syllable_count(form) - _syllable_count(word)) <= 1 for form in forms):
                continue  # 길이가 많이 다르면 다른 말
            if any(_pattern(form, term.get("kind", "")).search(text) for form in forms):
                continue  # 이미 맞게 적힌 이름
            if any(_fold(form) in skipped for form in forms):
                continue
            scores[number] = max(scores.get(number, 0.0), len(key) * 10 + float(term.get("freq") or 0) / 100)
    ranked = sorted(scores, key=lambda number: -scores[number])[:limit]
    return [terms[number].get("en") or terms[number].get("ko") for number in ranked]
