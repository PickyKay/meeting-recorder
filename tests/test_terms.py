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


def test_hint_priority_forms_and_budget():
    table = [
        {"en": "Sample Campaign", "ko": "샘플 캠페인", "kind": "term", "freq": 1},
        {"en": "GMV", "ko": "", "kind": "term", "freq": 90},
        {"en": "Minsu", "ko": "민수", "kind": "person", "freq": 5},
        {"en": "", "ko": "영어없음", "kind": "term", "freq": 0},
    ]
    count = lambda text: len(text.replace(",", " ").split())
    # 자주 쓰는 것부터. 한국어 문장에도 서비스 이름은 영어 표기, 사람 이름만 한국어 표기
    assert terms.hint(table, "ko", count, budget=10) == "GMV, 민수, Sample Campaign, 영어없음"
    assert terms.hint(table, "en", count, budget=10) == "GMV, Minsu, Sample Campaign, 영어없음"
    # 한도를 넘는 긴 이름은 건너뛰고 다음 것을 넣는다
    assert terms.hint(table, "en", count, budget=2) == "GMV, Minsu"
    # boost(참석자·방금 나온 말)는 맨 앞에. 한국어 이름으로도 찾는다
    assert terms.hint(table, "en", count, budget=3, boost=["샘플 캠페인"]).startswith("Sample Campaign")
    assert terms.mentioned("민수님이 GMV를 봤어요", table) == ["GMV", "Minsu"]


def test_fix_follows_script_case_and_language_marks():
    table = [
        {"en": "Ann", "ko": "지아", "heard": ["anh"], "kind": "person"},
        {"en": "TAP", "ko": "탭", "heard": ["TAP"]},
        {"en": "Acme", "ko": "애크미", "heard": ["Acne", "아크미"]},
        {"en": "Shifty", "ko": "시프티", "heard": ["ko:Shift"]},
        {"en": "Jay", "ko": "제이", "heard": ["ko:J"], "kind": "person"},
    ]
    assert terms.fix("ANH met anh.", table, "en") == "Ann met Ann."     # 소문자 표기는 대소문자 안 가림
    assert terms.fix("anh님이 왔어요", table, "ko") == "Ann님이 왔어요"      # 영어로 잘못 적힌 것은 영어 이름으로
    assert terms.fix("Anhui anhydrous", table, "en") == "Anhui anhydrous"
    assert terms.fix("TAP tap", table, "ko") == "TAP tap"
    assert terms.fix("Acne is here, acne is not. 아크미도", table, "en") == "Acme is here, acne is not. 애크미도"
    assert terms.fix("Shift로 찍어요", table, "ko") == "Shifty로 찍어요"
    assert terms.fix("Shift the schedule", table, "en") == "Shift the schedule"   # ko: 표시는 한국어 문장에서만
    assert terms.fix("J가 했고 J님도, J뷰티와 P.J는", table, "ko") == "Jay가 했고 Jay님도, J뷰티와 P.J는"


def test_correct_fixes_near_spellings_only():
    table = [
        {"en": "Acmeville", "ko": "애크미빌", "aliases": ["애크미빌 이십사", "Acme Ville"], "kind": "brand"},
        {"en": "Sujin", "ko": "수진", "aliases": [], "kind": "person"},
        {"en": "Taeho", "ko": "태호", "aliases": [], "kind": "person"},
        {"en": "Marigold", "ko": "마리골드", "aliases": [], "kind": "person"},
        {"en": "Selpora", "ko": "셀포라", "aliases": [], "kind": "brand"},
        {"en": "Justin", "ko": "", "aliases": [], "kind": "person"},
        {"en": "Minjun", "ko": "", "aliases": [], "kind": "person"},
        {"en": "Minjin", "ko": "", "aliases": [], "kind": "person"},
    ]
    assert terms.correct("애크미벨이랑 에크미빌은", table, "ko") == "애크미빌이랑 애크미빌은"
    assert terms.correct("마리골두가 왔어요", table, "ko") == "마리골드가 왔어요"
    assert terms.correct("수친님한테, 태오 씨가", table, "ko") == "수진님한테, 태호 씨가"       # 두 글자 이름은 님·씨가 붙을 때만
    assert terms.correct("수친을 했어요. 셀포가 재생돼요.", table, "ko") == "수친을 했어요. 셀포가 재생돼요."  # 평범한 말은 그대로
    assert terms.correct("Su-jin and Acmevile joined. Acme-Ville too.", table, "en") == "Sujin and Acmeville joined. Acmeville too."
    assert terms.correct("Just in time for acmevile.", table, "en") == "Just in time for acmevile."   # 이름처럼 안 생긴 말
    assert terms.correct("We met Minjan today.", table, "en") == "We met Minjan today."             # 비슷한 이름이 둘: 고르지 않음
    assert terms.correct("", table, "ko") == "" and terms.correct("안녕하세요", [], "ko") == "안녕하세요"


def test_skeleton_and_candidates():
    assert terms.skeleton("Taeho") == terms.skeleton("Tayo") == terms.skeleton("태호") == "t"
    assert terms.skeleton("Olive Young") == terms.skeleton("all of Young")
    table = [
        {"en": "Olive Young", "ko": "올리브영", "aliases": [], "kind": "brand", "freq": 6},
        {"en": "Minsu", "ko": "민수", "aliases": [], "kind": "person", "freq": 3},
        {"en": "Detail Lab", "ko": "", "aliases": [], "kind": "brand", "freq": 1},
    ]
    assert terms.candidates("Taeho handles the all of Young event.", table, "en") == ["Olive Young"]
    assert terms.candidates("Min Sue will join.", table, "en") == ["Minsu"]
    assert terms.candidates("만수님이 온대요", table, "ko") == ["Minsu"]
    assert terms.candidates("만수를 누려요", table, "ko") == []                      # 님·씨 없는 짧은 말은 보지 않는다
    assert terms.candidates("민수님이 왔어요", table, "ko") == []                     # 이미 맞는 이름
    assert terms.candidates("We need more detail in the lab.", table, "en") == []   # 평범한 말
    assert terms.candidates("the all of Young event", table, "en", skip=["Olive Young"]) == []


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


def test_post_meeting_transcript_uses_terms_and_mixed_languages(tmp_path):
    from meetrec import i18n, transcribe
    from meetrec.transcribe_worker import is_mixed

    # 한·영이 섞인 미팅인지: 둘째 언어가 1곳 이상이고 10% 이상
    assert is_mixed({"votes": {"ko": 5, "en": 3}, "windows": 8}, ["ko", "en"])
    assert is_mixed({"votes": {"ko": 7, "en": 1}, "windows": 8}, ["ko", "en"])
    assert not is_mixed({"votes": {"ko": 23, "en": 1}, "windows": 24}, ["ko", "en"])
    assert not is_mixed({"votes": {"ko": 8}, "windows": 8}, ["ko", "en"])
    assert not is_mixed(None, ["ko", "en"])

    table = tmp_path / "terms.csv"
    table.write_text("en,ko,heard,kind\nAcmeville,애크미빌,Acne Ville,brand\nSujin,수진,,person\n", encoding="utf-8")
    segments = [
        {"start": 0.0, "end": 1.0, "text": "미팅."},                                      # 힌트를 되뇐 구간은 뺀다
        {"start": 1.0, "end": 3.0, "text": "에크미빌 건은 수친님이 봐요."},
        {"start": 3.0, "end": 5.0, "text": "Acne Ville is ready.", "language": "en"},     # 구간마다 언어가 다를 수 있다
    ]
    fixed = transcribe.fix_terms(segments, str(table), "ko+en", "주간 미팅")
    assert [s["text"] for s in fixed] == ["애크미빌 건은 수진님이 봐요.", "Acmeville is ready."]
    assert transcribe.fix_terms(segments[1:2], "", "ko")[0]["text"] == "에크미빌 건은 수친님이 봐요."   # 용어표가 없으면 그대로

    i18n.use("ko")
    try:
        assert transcribe.language_name("en+ko") == "영어·한국어"
        assert transcribe.language_name("ko") == "한국어"
        i18n.use("en")
        assert transcribe.language_name("en+ko") == "English·Korean"
    finally:
        i18n.use("ko")
