"""마이크·듣는 기기 선택: 마지막 선택 기억, 연결 안 됐으면 맥북 기기로."""

from __future__ import annotations

from meetrec import devices, i18n

MIC = {"uid": "BuiltInMicrophoneDevice", "name": "MacBook Air 마이크", "inputs": 1, "outputs": 0, "transport": "bltn", "aggregate": False}
SPK = {"uid": "BuiltInSpeakerDevice", "name": "MacBook Air 스피커", "inputs": 0, "outputs": 2, "transport": "bltn", "aggregate": False}
AIRPODS = {"uid": "AA-BB:input", "name": "심의 AirPods Pro", "inputs": 1, "outputs": 2, "transport": "blue", "aggregate": False}
BH = {"uid": "BlackHole2ch_UID", "name": "BlackHole 2ch", "inputs": 2, "outputs": 2, "transport": "virt", "aggregate": False}
ZOOM = {"uid": "zoom.us.zoomaudiodevice.001", "name": "ZoomAudioDevice", "inputs": 2, "outputs": 2, "transport": "virt", "aggregate": False}
AGG = {"uid": "com.picky.meetingrec.input", "name": "MeetingRec Input", "inputs": 3, "outputs": 2, "transport": "grup", "aggregate": True}
SAVED_AIRPODS = {"input": {"uid": AIRPODS["uid"], "name": AIRPODS["name"]}, "output": {"uid": AIRPODS["uid"], "name": AIRPODS["name"]}}


def test_lists_only_real_devices():
    r = devices.resolve([MIC, SPK, AIRPODS, BH, ZOOM, AGG], {})
    assert [d["name"] for d in r["inputs"]] == ["MacBook Air 마이크", "심의 AirPods Pro"]
    assert [d["name"] for d in r["outputs"]] == ["MacBook Air 스피커", "심의 AirPods Pro"]


def test_default_is_macbook_mic_and_speaker():
    r = devices.resolve([MIC, SPK, AIRPODS, BH], {})
    assert r["input"] is MIC and r["output"] is SPK and r["notes"] == []


def test_remembers_last_choice_when_connected():
    r = devices.resolve([MIC, SPK, AIRPODS, BH], SAVED_AIRPODS)
    assert r["input"] is AIRPODS and r["output"] is AIRPODS and r["notes"] == []


def test_falls_back_to_macbook_when_airpods_missing():
    r = devices.resolve([MIC, SPK, BH, ZOOM], SAVED_AIRPODS)
    assert r["input"] is MIC and r["output"] is SPK
    assert r["notes"] == ["지난번 기기(심의 AirPods Pro)가 연결돼 있지 않아 MacBook Air 마이크·MacBook Air 스피커를 써요"]


def test_wired_headphones_preferred_over_speaker_for_fallback():
    hp = {"uid": "BuiltInHeadphoneOutputDevice", "name": "외장 헤드폰", "inputs": 0, "outputs": 2, "transport": "bltn", "aggregate": False}
    r = devices.resolve([MIC, SPK, hp], {})
    assert r["output"] is hp


def test_legacy_config_mic_used_when_nothing_chosen():
    yeti = {"uid": "yeti", "name": "Yeti Stereo Microphone", "inputs": 2, "outputs": 2, "transport": "usb ", "aggregate": False}
    assert devices.resolve([MIC, SPK, yeti], {}, legacy_mic="yeti")["input"] is yeti


def test_display_name_translates_only_macos_korean_device_terms_in_english():
    i18n.use("en")
    try:
        assert devices.display_name("MacBook Pro 마이크") == "MacBook Pro Microphone"
        assert devices.display_name("MacBook Pro 스피커") == "MacBook Pro Speakers"
        assert devices.display_name("외장 마이크") == "External Microphone"
        assert devices.display_name("외장 헤드폰") == "External Headphones"
        assert devices.display_name("심의 AirPods Pro") == "심의 AirPods Pro"
    finally:
        i18n.use("ko")
    assert devices.display_name("외장 마이크") == "외장 마이크"
