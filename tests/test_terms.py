"""실시간 전사·번역 용어표 테스트."""

from __future__ import annotations

import time

from meetrec import terms


def test_load_bom_old_names_and_missing(tmp_path):
    path = tmp_path / "terms.csv"
    path.write_text(
        "\ufeffen,ko,old_names,heard,no_translate,guess,unknown\n"
        "Sample Campaign,샘플 캠페인,SC|Old Campaign,Sample Camp|SampleCampaign,y,,ignored\n"
        ",민수,민수님,민우,,y,ignored\n"
        ",,,,,,,\n",
        encoding="utf-8",
    )
    loaded = terms.load(path)
    assert len(loaded) == 2
    assert loaded[0]["aliases"] == ["SC", "Old Campaign"]
    assert loaded[0]["heard"] == ["Sample Camp", "SampleCampaign"]
    assert loaded[0]["no_translate"] is True
    assert loaded[1]["guess"] is True
    assert terms.load(tmp_path / "missing.csv") == []

    first = terms.load(path)
    time.sleep(0.002)
    path.write_text("en,ko\nGMV,지엠브이\n", encoding="utf-8")
    assert terms.load(path) is not first
    assert terms.load(path)[0]["en"] == "GMV"


def test_hint_budget_and_file_order():
    table = [
        {"en": "Sample Campaign", "ko": "샘플 캠페인"},
        {"en": "GMV", "ko": "지엠브이"},
        {"en": "Last", "ko": "마지막"},
        {"en": "", "ko": "영어없음"},
    ]
    count = lambda text: len(text.split())
    assert terms.hint(table, "en", count, budget=3) == "Sample Campaign, GMV"
    assert terms.hint(table, "ko", lambda text: len(text), budget=len("샘플 캠페인")) == "샘플 캠페인"


def test_fix_case_boundaries_targets_and_acronyms():
    table = [
        {"en": "Ann", "ko": "지아", "heard": ["an"]},
        {"en": "TAP", "ko": "탭", "heard": ["TAP"]},
    ]
    assert terms.fix("AN met an.", table, "en") == "Ann met Ann."
    assert terms.fix("an님이 왔어요", table, "ko") == "지아님이 왔어요"
    assert terms.fix("Annual anvil", table, "en") == "Annual anvil"
    assert terms.fix("TAP tap", table, "ko") == "탭 tap"


def test_glossary_boundaries_alias_flags_and_order():
    table = [
        {"en": "Event", "ko": "이벤트", "aliases": [], "no_translate": False, "guess": False},
        {"en": "Sample Campaign", "ko": "샘플 캠페인", "aliases": ["SC"],
         "no_translate": True, "guess": False},
        {"en": "Minsu", "ko": "민수", "aliases": ["민수님"], "no_translate": False, "guess": True},
        {"en": "ordinary", "ko": "", "aliases": [], "no_translate": False, "guess": False},
        {"en": "TAP", "ko": "탭", "aliases": [], "no_translate": False, "guess": False},
    ]
    found = terms.glossary("prevent Event and Sample Campaign with SC", table, "en")
    assert found[0] == ("Sample Campaign", "Sample Campaign")
    assert ("Event", "이벤트") in found
    assert ("SC", "Sample Campaign") in found
    assert terms.glossary("prevent Annual", table, "en") == []
    assert terms.glossary("민수님이 왔어요", table, "ko")[0] == ("민수님", "Minsu")
    assert terms.glossary("Minsu ordinary", table, "en") == [("Minsu", "Minsu")]
    assert terms.glossary("tap TAP", table, "en") == [("TAP", "탭")]


def test_korean_matching_boundaries_people_and_whitespace():
    table = [
        {"en": "Jay", "ko": "제이", "kind": "person", "aliases": []},
        {"en": "Radi", "ko": "라디", "kind": "person", "aliases": []},
        {"en": "Taeho", "ko": "태호", "kind": "person", "aliases": []},
        {"en": "Sujin", "ko": "수진", "kind": "person", "aliases": []},
        {"en": "Available stock", "ko": "가용재고", "kind": "term", "aliases": []},
        {"en": "Settlement sheet", "ko": "정산 시트", "kind": "term", "aliases": []},
    ]

    assert terms.glossary("오제이 라디오 제이스", table, "ko") == []
    found = terms.glossary("제이님이 태호이가 수진 씨를 만났어요", table, "ko")
    assert ("제이", "Jay") in found
    assert ("태호", "Taeho") in found
    assert ("수진", "Sujin") in found

    found = terms.glossary("가용 재고와 정산시트를 봐요", table, "ko")
    assert ("가용 재고", "Available stock") in found
    assert ("정산시트", "Settlement sheet") in found


def test_fix_korean_heard_uses_person_boundaries():
    table = [{"en": "Taeho", "ko": "태호", "kind": "person", "heard": ["테호"]}]
    assert terms.fix("테호님이 왔어요", table, "ko") == "태호님이 왔어요"
    assert terms.fix("디테호와 테호제이스", table, "ko") == "디테호와 테호제이스"
