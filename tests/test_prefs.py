"""콘솔 설정(받는 사람·콘솔 미팅) 저장."""

from __future__ import annotations

import pytest

from meetrec import labels, prefs
from meetrec.config import load_config
from meetrec.gcal import console_meeting


@pytest.fixture(autouse=True)
def tmp_prefs(tmp_path, monkeypatch):
    monkeypatch.setattr(prefs, "PREFS_PATH", tmp_path / "console.json")


def test_recipients_default_is_account_then_saved_selection():
    known, selected = prefs.recipients("me@pickycorp.com")
    assert known == ["me@pickycorp.com"] and selected == ["me@pickycorp.com"]
    assert prefs.add_recipient("Team@PickyCorp.com")
    assert not prefs.add_recipient("not-an-email")
    prefs.set_default_recipients(["team@pickycorp.com"])
    known, selected = prefs.recipients("me@pickycorp.com")
    assert known == ["me@pickycorp.com", "team@pickycorp.com"] and selected == ["team@pickycorp.com"]
    prefs.remove_recipient("team@pickycorp.com")
    assert prefs.recipients("me@pickycorp.com") == (["me@pickycorp.com"], ["me@pickycorp.com"])


def test_parse_emails():
    assert prefs.parse_emails("Kim <kim@abc.co.kr>, lee@abc.co.kr; bad, kim@abc.co.kr") == ["kim@abc.co.kr", "lee@abc.co.kr"]


def test_summary_engine_default_and_validation():
    assert prefs.summary_engine() == "off"
    assert load_config(prefs.PREFS_PATH.parent / "none.yaml")["summary"] == {"timeout_sec": 240}
    prefs.set_summary_engine("claude:sonnet")
    assert prefs.summary_engine() == "claude:sonnet"
    prefs.set_summary_engine("unknown")
    assert prefs.summary_engine() == "off"


def test_console_meetings_saved_and_labeled():
    m = prefs.add_meeting("ABC뷰티 주간 리뷰", ["kim@abcbeauty.co.kr"])
    assert prefs.meetings()[0]["id"] == m["id"]
    cfg = load_config(prefs.PREFS_PATH.parent / "none.yaml")
    meeting = console_meeting(m["title"], m["attendees"], m["id"])
    assert labels.classify(meeting, cfg, "me@pickycorp.com") == ["abcbeauty"]
    # 참석자 없이 만든 콘솔 미팅은 '내부'
    assert labels.classify(console_meeting("브레인스토밍", []), cfg, "me@pickycorp.com") == ["내부"]
    prefs.delete_meeting(m["id"])
    assert prefs.meetings() == []


def test_audio_choice_per_mode_and_legacy():
    data = prefs.load()
    data["audio"] = {"input": {"uid": "old-mic", "name": "옛 마이크"}}  # 예전 형식 → 비대면으로 읽힘
    prefs.save(data)
    assert prefs.audio_choice("online")["input"]["uid"] == "old-mic"
    assert prefs.audio_choice("inperson") == {}
    prefs.set_audio_choice("output", "spk", "스피커", "inperson")
    prefs.set_audio_choice("output", "pods", "에어팟", "online")
    assert prefs.audio_choice("inperson") == {"output": {"uid": "spk", "name": "스피커"}}
    assert prefs.audio_choice("online")["output"]["uid"] == "pods" and prefs.audio_choice("online")["input"]["uid"] == "old-mic"
    assert prefs.last_mode() == "online"
    prefs.set_last_mode("inperson")
    assert prefs.last_mode() == "inperson"


def test_recipient_groups_select_and_expand():
    g = prefs.add_group_text("#Team-Room a@example.com, b@example.com; me@example.com bad")
    assert g == {"name": "#team-room", "emails": ["a@example.com", "b@example.com", "me@example.com"]}
    assert prefs.add_group_text("#빈그룹") is None and prefs.set_group("no spaces allowed", ["a@example.com"]) is None
    assert prefs.is_recipient("#team-room") and not prefs.is_recipient("#unknown")
    # 기본 선택에 그룹을 넣을 수 있고, 주소 목록(known)에는 멤버가 섞이지 않는다
    prefs.set_default_recipients(["me@example.com", "#team-room", "#unknown"])
    known, selected = prefs.recipients("me@example.com")
    assert known == ["me@example.com"] and selected == ["me@example.com", "#team-room"]
    # 보낼 때는 멤버 주소로 펼치고 중복은 한 번만
    assert prefs.expand_recipients(selected) == ["me@example.com", "a@example.com", "b@example.com"]
    # 그룹을 지우면 선택에서도 빠진다
    prefs.remove_recipient("#team-room")
    assert prefs.groups() == [] and prefs.recipients("me@example.com")[1] == ["me@example.com"]
