"""파이프라인·출력·실시간 보기 영어 UI 검증."""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from meetrec import audiodev, callmode, display, i18n, jobs, mailer, transcribe
from meetrec.live import LiveSession
from meetrec import live_worker
from meetrec.live_worker import localized_page


HANGUL = re.compile(r"[가-힣]")
KST = timezone(timedelta(hours=9))


@pytest.fixture(autouse=True)
def reset_language():
    i18n.use("en")
    yield
    i18n.use("ko")


def _job() -> dict:
    return {
        "id": "job-1",
        "meeting": {
            "source": "calendar",
            "title": "Weekly review",
            "start": "2026-12-22T10:00:00+09:00",
            "end": "2026-12-22T11:00:00+09:00",
            "attendees": [{"email": "lee@example.com", "name": "Lee", "response": "accepted"}],
            "organizer": {"email": "alex@example.com", "name": "Alex"},
            "location": "Room 3",
            "conference": "",
            "html_link": "",
        },
        "recording": {
            "started_at": "2026-12-22T10:02:00+09:00",
            "ended_at": "2026-12-22T10:32:00+09:00",
            "duration_sec": 1800,
        },
        "transcript": {"language": "en", "auto": True},
    }


def test_english_transcript_has_english_header_and_body():
    header = mailer.meeting_info_text(_job(), [])
    body = transcribe.segments_to_text([{"start": 1.0, "text": "Hello from the meeting."}])
    transcript = f"{header}\n\n{'─' * 40}\n\n{body}\n"

    assert "Meeting: Weekly review" in transcript
    assert "Transcription language: English (auto-detected)" in transcript
    assert not HANGUL.search(transcript)


def test_english_pause_line():
    job = _job()
    job["recording"]["pauses"] = [
        {"at": "2026-12-22T10:10:00+09:00", "resumed": "2026-12-22T10:11:05+09:00"},
    ]
    assert "Paused: 1 time(s), 1m 5s in total" in mailer.meeting_info_text(job, [])


def test_english_email_subject_and_body_have_no_hangul():
    job = _job()
    message = mailer.build_message(
        job=job,
        my_email="alex@example.com",
        to_email="lee@example.com",
        part=1,
        total=1,
        audio_path=None,
        audio_filename="recording.m4a",
        transcript_path=None,
        transcript_filename="transcript.txt",
        transcript_text="Hello from the meeting.",
        label_names=[],
    )
    text = message.get_body(("plain",)).get_content()

    assert message["Subject"] == "[Meeting Recorder] Weekly review | 2026-12-22"
    assert "Transcript" in text
    assert not HANGUL.search(str(message["Subject"]) + text)


def test_english_pipeline_labels_and_relative_time():
    now = datetime(2026, 12, 22, 11, 0, tzinfo=KST)

    assert jobs.step_label("compressed") == "Transcribing"
    assert callmode.mode_label("inperson") == "In person"
    assert callmode.detect([]) == (
        "inperson",
        "No video call (Google Meet, Teams, or Zoom) is open, so In person was selected",
    )
    assert display.short_when(datetime(2026, 12, 22, 9, 32, tzinfo=KST), now) == "Today 09:32"
    assert display.short_when(datetime(2026, 12, 21, 20, 10, tzinfo=KST), now) == "Yesterday 20:10"


def test_worker_replaces_ui_language_placeholder():
    page = Path(live_worker.__file__).with_name("live_view.html").read_bytes()

    english = localized_page(page, "en")
    korean = localized_page(page, None)

    assert page.count(b"__UI_LANG__") == 2
    assert b"__UI_LANG__" not in english
    assert b'<html lang="en">' in english and b'const UI_LANG = "en"' in english
    assert b'<html lang="ko">' in korean and b'const UI_LANG = "ko"' in korean


def test_live_session_captures_ui_language(tmp_path):
    pcm = tmp_path / "recording.pcm"
    pcm.write_bytes(b"")
    session = LiveSession(
        tmp_path, pcm, 48000,
        {"whisper": {}, "live": {"translate": {"enabled": False}}},
        "Weekly review", lambda: None,
    )

    i18n.use("ko")
    assert session.options["ui_lang"] == "en"
    assert session._t("한국어", "English") == "English"


def test_known_audio_helper_error_is_english():
    assert audiodev.error_message("마이크 'Desk Mic'를 찾을 수 없습니다.", "no_mic") == (
        "Microphone 'Desk Mic' was not found."
    )
    unknown = "새로운 도우미 오류"
    assert audiodev.error_message(unknown, "future_code") == unknown


def test_korean_mode_keeps_existing_strings():
    i18n.use("ko")
    now = datetime(2026, 12, 22, 11, 0, tzinfo=KST)

    assert jobs.step_label("compressed") == "전사 중"
    assert callmode.mode_label("inperson") == "대면"
    assert display.short_when(datetime(2026, 12, 22, 9, 32, tzinfo=KST), now) == "오늘 09:32"
