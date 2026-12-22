"""Google 계정·오디오 기기 없이 돌릴 수 있는 핵심 로직 테스트.

  .venv/bin/python -m pytest tests -q
"""

from __future__ import annotations

from email import message_from_bytes, policy
from pathlib import Path

import numpy as np
import pytest

from meetrec import audio, labels, mailer, transcribe
from meetrec.config import DEFAULTS, load_config
from meetrec.hotkey import parse
from meetrec.recorder import Recorder, build_mixer


def _cfg(**over):
    cfg = load_config(Path("/nonexistent.yaml"))
    cfg["domain_labels"] = {"abcbeauty.co.kr": "ABC뷰티", "gmail.com": "미분류"}
    cfg.update(over)
    return cfg


def _meeting(*emails, source="calendar"):
    return {
        "source": source,
        "title": "주간 싱크",
        "start": "2026-11-17T14:00:00+09:00",
        "end": "2026-11-17T15:00:00+09:00",
        "attendees": [{"email": e, "name": "", "response": "accepted"} for e in emails],
        "organizer": {"email": emails[0] if emails else "", "name": ""},
        "location": "",
        "conference": "https://meet.google.com/abc-defg-hij",
        "html_link": "https://calendar.google.com/x",
    }


# ---------------- 라벨 ----------------

def test_label_internal_only():
    m = _meeting("me@pickycorp.com", "kim@pickycorp.com")
    assert labels.classify(m, _cfg(), "me@pickycorp.com") == ["내부"]


def test_label_mapped_client_and_subdomain():
    m = _meeting("me@pickycorp.com", "lee@abcbeauty.co.kr", "park@kr.abcbeauty.co.kr")
    assert labels.classify(m, _cfg(), "me@pickycorp.com") == ["ABC뷰티"]


def test_label_unmapped_domain_policy():
    m = _meeting("me@pickycorp.com", "a@newbrand.com")
    assert labels.classify(m, _cfg(), "me@pickycorp.com") == ["newbrand"]
    cfg = _cfg()
    cfg["labels"]["unmapped_policy"] = "unclassified"
    assert labels.classify(m, cfg, "me@pickycorp.com") == ["미분류"]


def _titled(title, *emails):
    m = _meeting(*emails)
    m["title"] = title
    return m


def test_label_auto_name_from_title_and_domain():
    cfg = load_config(Path("/nonexistent.yaml"))  # 매핑 없음 = 실제 기본 상태
    me = "me@pickycorp.com"
    # 미팅명에 회사 이름이 있으면 미팅명 표기 그대로
    m = _titled("ACME(에이크미) 메타·틱톡샵 광고 미팅", me, "a@acme-korea.com", "b@globex-global.com")
    assert labels.classify(m, cfg, me) == ["ACME", "globex-global"]
    # 없으면 도메인의 회사 부분 (co.kr 등 국가 도메인 처리)
    assert labels.classify(_titled("북미 판매 대행 계약 협의", me, "x@initech.co.kr"), cfg, me) == ["initech"]
    assert labels.classify(_titled("주간 싱크", me, "x@mail.kr.abcbeauty.co.kr"), cfg, me) == ["abcbeauty"]
    # 단어 일부만 겹치는 건 무시 (initech ≠ "Initechnology")
    assert labels.name_from_title("initech", "Initechnology 미팅") is None
    # 개인 메일만 있으면 미분류, 고객사와 함께면 생략
    assert labels.classify(_titled("커피챗", me, "a@naver.com"), cfg, me) == ["미분류"]
    assert labels.classify(_titled("커피챗", me, "a@gmail.com", "b@abc.co.kr"), cfg, me) == ["abc"]


def test_label_learned_name_stays_consistent(tmp_path):
    cfg = load_config(Path("/nonexistent.yaml"))
    me = "me@pickycorp.com"
    path = tmp_path / "label_names.json"
    learned = labels.load_learned(path)
    assert labels.classify(_titled("ACME 광고 미팅", me, "a@acme-korea.com"), cfg, me, learned) == ["ACME"]
    labels.save_learned(path, learned)
    # 다음 미팅은 미팅명에 회사 이름이 없어도 처음 정한 이름 그대로
    learned2 = labels.load_learned(path)
    assert labels.classify(_titled("주간 리뷰", me, "c@acme-korea.com"), cfg, me, learned2) == ["ACME"]
    # 설정 파일 매핑이 있으면 그게 우선
    cfg["domain_labels"] = {"acme-korea.com": "에이크미"}
    assert labels.classify(_titled("주간 리뷰", me, "c@acme-korea.com"), cfg, me, learned2) == ["에이크미"]


def test_label_gmail_dropped_when_client_present():
    m = _meeting("me@pickycorp.com", "a@gmail.com", "b@abcbeauty.co.kr")
    assert labels.classify(m, _cfg(), "me@pickycorp.com") == ["ABC뷰티"]
    m2 = _meeting("me@pickycorp.com", "a@gmail.com")
    assert labels.classify(m2, _cfg(), "me@pickycorp.com") == ["미분류"]


def test_label_ignores_rooms_and_manual():
    m = _meeting("me@pickycorp.com", "c_123@resource.calendar.google.com")
    assert labels.classify(m, _cfg(), "me@pickycorp.com") == ["내부"]
    assert labels.classify(_meeting(source="manual"), _cfg(), "") == ["내부"]


def test_full_label_names_single_label_by_default():
    assert labels.full_label_names(["ABC뷰티"], _cfg()) == ["미팅녹취"]
    cfg = _cfg()
    cfg["labels"]["per_client"] = True
    assert labels.full_label_names(["ABC뷰티"], cfg) == ["미팅녹취", "미팅녹취/ABC뷰티"]


# ---------------- 단축키 / 믹서 ----------------

def test_hotkey_parse():
    code, mods, label = parse("ctrl+alt+cmd+r")
    assert code == 0x0F and mods == 0x1000 | 0x0800 | 0x0100 and label == "⌃⌥⌘R"
    with pytest.raises(ValueError):
        parse("r")


def test_mixer_three_channels():
    mix, sys_idx, mic_idx = build_mixer(3, DEFAULTS["mix"])
    assert sys_idx == [0, 1] and mic_idx == [2]
    block = np.array([[0.2, 0.4, 0.5]], dtype=np.float32)
    assert np.allclose(mix(block), [0.3 + 0.5])


def test_mixer_fallback_when_channels_mismatch():
    mix, sys_idx, _ = build_mixer(1, {"system_channels": [2], "mic_channels": [3]})
    assert sys_idx == [0]
    assert np.allclose(mix(np.array([[0.5]], dtype=np.float32)), [0.5])


def test_recorder_writer_produces_pcm(tmp_path):
    """오디오 기기 없이 콜백→기록 경로를 검증."""
    r = Recorder("dummy", tmp_path / "rec.pcm", DEFAULTS["mix"])
    r.samplerate, r.channels = 48000, 3
    r._mix, r._sys_idx, r._mic_idx = build_mixer(3, DEFAULTS["mix"])
    r._file = open(r.out_path, "ab")
    import threading

    r._writer = threading.Thread(target=r._write_loop)
    r._writer.start()
    for _ in range(10):
        r._callback(np.full((4800, 3), 0.1, dtype=np.float32), 4800, None, None)
    duration = r.stop()
    assert duration == pytest.approx(1.0)
    data = np.fromfile(r.out_path, dtype="<i2")
    assert len(data) == 48000 and abs(data[0] - int(0.2 * 32767)) <= 1
    assert r.system_peak == pytest.approx(0.1) and r.mic_peak == pytest.approx(0.1)


def test_recorder_pause_discards_callbacks_and_excludes_time(tmp_path, monkeypatch):
    import meetrec.recorder as module

    now = [200.0]
    monkeypatch.setattr(module.time, "time", lambda: now[0])
    r = Recorder("dummy", tmp_path / "rec.pcm", DEFAULTS["mix"])
    r.started_at = now[0]
    now[0] = 204.0
    r.pause()
    status = type("Status", (), {"input_overflow": False})()
    r._callback(np.ones((8, 3), dtype=np.float32), 8, None, status)
    assert r.paused and r._q.empty() and r.elapsed == 4.0
    now[0] = 214.0
    assert r.elapsed == 4.0
    r.resume()
    now[0] = 217.0
    r._callback(np.ones((8, 3), dtype=np.float32), 8, None, status)
    assert not r.paused and not r._q.empty() and r.elapsed == 7.0


# ---------------- 오디오 압축·분할 ----------------

def _make_pcm(path: Path, seconds: int, sr: int = 48000):
    """잡음 섞인 테스트 음성 대신 쓰는 소리 (ffmpeg 없이 numpy로)."""
    rng = np.random.default_rng(0)
    x = rng.normal(0, 0.12, seconds * sr).astype(np.float32)
    x += 0.2 * np.sin(2 * np.pi * 220 * np.arange(seconds * sr) / sr).astype(np.float32)
    (np.clip(x, -1, 1) * 32767).astype("<i2").tofile(path)


def test_compress_and_split(tmp_path):
    pcm = tmp_path / "rec.pcm"
    _make_pcm(pcm, 600)  # 10분
    m4a = audio.pcm_to_m4a(pcm, 48000, tmp_path / "audio.m4a", "32k")
    size = m4a.stat().st_size
    # 32kbps * 600s ≈ 2.4MB
    assert 1.8e6 < size < 3.0e6, size
    assert audio.duration_sec(m4a) == pytest.approx(600, abs=1)

    wav = audio.pcm_to_wav16k(pcm, 48000, tmp_path / "w.wav")
    assert wav.stat().st_size == pytest.approx(600 * 16000 * 2 + 44, rel=0.01)

    # 한도보다 작으면 그대로
    assert audio.split_by_size(m4a, 18_000_000, tmp_path, "part") == [m4a]
    # 1MB 한도 → 3~4조각, 각 조각 1MB 이하, 길이 합 ≈ 원본
    parts = audio.split_by_size(m4a, 1_000_000, tmp_path, "part")
    assert len(parts) >= 3
    assert all(p.stat().st_size <= 1_000_000 for p in parts)
    assert sum(audio.duration_sec(p) for p in parts) == pytest.approx(600, abs=2)


# ---------------- 전사문 정리 ----------------

def test_clean_segments():
    segs = [
        {"start": 0, "end": 2, "text": " 안녕하세요 ", "no_speech_prob": 0.1, "avg_logprob": -0.3},
        {"start": 2, "end": 4, "text": "시청해주셔서 감사합니다.", "no_speech_prob": 0.1, "avg_logprob": -0.3},
        {"start": 4, "end": 6, "text": "잡음", "no_speech_prob": 0.9, "avg_logprob": -1.5},
        {"start": 6, "end": 8, "text": "GMV 목표는", "no_speech_prob": 0.0, "avg_logprob": -0.2},
        {"start": 8, "end": 9, "text": "GMV 목표는", "no_speech_prob": 0.0, "avg_logprob": -0.2},
        {"start": 9, "end": 10, "text": "GMV 목표는", "no_speech_prob": 0.0, "avg_logprob": -0.2},
    ]
    out = transcribe.clean_segments(segs, DEFAULTS["whisper"]["drop_phrases"])
    assert [s["text"] for s in out] == ["안녕하세요", "GMV 목표는", "GMV 목표는"]
    assert transcribe.segments_to_text(out).startswith("[00:00:00] 안녕하세요")
    assert transcribe.fmt_ts(3725) == "01:02:05"


# ---------------- 메일 구성 ----------------

def _job():
    return {
        "id": "20261117-140201",
        "meeting": _meeting("me@pickycorp.com", "lee@abcbeauty.co.kr"),
        "recording": {
            "started_at": "2026-11-17T14:02:01+09:00",
            "ended_at": "2026-11-17T14:58:30+09:00",
            "duration_sec": 3389.0,
            "audio_check": {"system_peak": 0.0, "mic_peak": 0.5, "system_channels": True, "mic_channels": True},
        },
    }


def test_build_message_single_and_split(tmp_path):
    audio_file = tmp_path / "a.m4a"
    audio_file.write_bytes(b"\x00" * 1000)
    txt = tmp_path / "t.txt"
    txt.write_text("[00:00:01] 안녕하세요 TikTok Shop", encoding="utf-8")
    common = dict(
        job=_job(), my_email="me@pickycorp.com", audio_path=audio_file,
        transcript_filename="2026-11-17_주간_싱크_전사문.txt",
        transcript_text="[00:00:01] 안녕하세요 TikTok Shop", label_names=["미팅녹취", "미팅녹취/ABC뷰티"],
    )
    msg = mailer.build_message(part=1, total=1, audio_filename="2026-11-17_주간_싱크.m4a", transcript_path=txt, **common)
    parsed = message_from_bytes(msg.as_bytes(), policy=policy.default)
    assert parsed["Subject"] == "[미팅녹취] 주간 싱크 | 2026-11-17"
    assert parsed["To"] == "me@pickycorp.com"
    body = parsed.get_body(("plain",)).get_content()
    assert "참석자 (2명)" in body and "안녕하세요 TikTok Shop" in body and "미팅녹취/ABC뷰티" in body
    assert "시스템 소리(상대방 음성)가 녹음되지 않았습니다" in body  # system_peak 0 경고
    assert "MRJOB 20261117-140201 1of1" in body
    names = [p.get_filename() for p in parsed.iter_attachments()]
    assert names == ["2026-11-17_주간_싱크.m4a", "2026-11-17_주간_싱크_전사문.txt"]
    assert mailer.attachment_size(msg) == 1000 + len(txt.read_bytes())

    msg2 = mailer.build_message(part=2, total=3, audio_filename="x_2of3.m4a", transcript_path=None, **common)
    parsed2 = message_from_bytes(msg2.as_bytes(), policy=policy.default)
    assert parsed2["Subject"] == "[미팅녹취] 주간 싱크 | 2026-11-17 (2/3)"
    assert [p.get_filename() for p in parsed2.iter_attachments()] == ["x_2of3.m4a"]
    assert "안녕하세요 TikTok Shop" not in parsed2.get_body(("plain",)).get_content()


def test_safe_filename():
    assert mailer.safe_filename('ABC/뷰티: "Q4" 리뷰') == "ABC_뷰티_Q4_리뷰"


def test_meeting_info_includes_pause_count_and_total():
    job = _job()
    job["recording"]["pauses"] = [
        {"at": "2026-11-17T14:10:00+09:00", "resumed": "2026-11-17T14:11:30+09:00"},
        {"at": "2026-11-17T14:20:00+09:00", "resumed": "2026-11-17T14:20:30+09:00"},
    ]
    assert "일시정지: 2번, 합계 2분 0초" in mailer.meeting_info_text(job, [])


def test_example_config_loads():
    cfg = load_config(Path(__file__).resolve().parent.parent / "config.example.yaml")
    assert cfg["input_device"] == "MeetingRec Input"
    assert cfg["domain_labels"] == {} and cfg["labels"]["unmapped_policy"] == "auto"
    assert cfg["mail"]["max_attachment_mb"] == 18
