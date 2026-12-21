"""윈도우 앱 컨트롤러 (기기·창 없이): 콘솔 상태, 녹음 시작·종료, 미팅 정하기, 팀 계정 메시지."""

from __future__ import annotations

from pathlib import Path

import pytest

from meetrec import jobs, prefs, winapp
from meetrec.config import load_config


class FakeRecorder:
    def __init__(self, out_path, mic_name="", mix_cfg=None):
        self.out_path = Path(out_path)
        self.samplerate, self.channels = 48000, 2
        self.mic_used, self.output_used = mic_name or "마이크 (Realtek)", "스피커 (Realtek)"
        self.overflows = 0
        self.restarts_without_audio = 0
        self.got_audio = True
        self.system_peak = self.mic_peak = 0.3
        self.stalled_for = 0.0
        self.elapsed = 0.0
        self._sys_idx = [0]
        self.seconds = 120

    def start(self):
        self.out_path.write_bytes(b"\0\0" * 48000)

    def levels(self):
        return 0.2, 0.1

    def output_changed(self):
        return False

    def restart_stream(self):
        return True

    def stop(self):
        return float(self.seconds)


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(winapp, "HISTORY_PATH", tmp_path / "history.jsonl")
    monkeypatch.setattr(prefs, "PREFS_PATH", tmp_path / "console.json")
    cfg = load_config(tmp_path / "none.yaml")
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["transcript_archive_dir"] = str(tmp_path / "archive")
    monkeypatch.setattr(winapp, "load_config", lambda: cfg)
    monkeypatch.setattr(winapp, "notify", lambda *a, **k: None)
    monkeypatch.setattr(winapp.winrec, "WasapiRecorder", FakeRecorder)
    monkeypatch.setattr(winapp.winrec, "list_devices", lambda: [
        {"uid": "마이크 (Realtek)", "name": "마이크 (Realtek)", "transport": "bltn", "inputs": 1, "outputs": 0},
    ])
    monkeypatch.setattr(winapp.wincall, "mic_users", lambda: [])
    monkeypatch.setattr(winapp.output, "google_connected", lambda: False)
    a = winapp.WinApp(background=True)
    a._page_ready = True
    return a


def test_console_state_has_windows_fields(app):
    s = app.console_state()
    assert s["platform"] == "windows" and s["computer"] in ("PC", "맥")
    assert s["capture"] == "wasapi" and s["capture_permission"] == "granted"
    assert s["audio"]["inputs"][0]["name"] == "마이크 (Realtek)"
    assert s["calendar"]["source"] == "none" and s["recording"] is None


def test_record_without_calendar_asks_name_then_queues(app, monkeypatch):
    asked = []
    monkeypatch.setattr(app, "_ask_meeting_name", lambda job, default: asked.append((job, default)))
    app.start_recording(mode="inperson")
    assert app.recorder is not None and app.job.data["recording"]["capture"] == "wasapi"
    # 캘린더가 없으면 이름을 묻는다 (기본 이름: 미팅 HH:MM)
    app._resolve_meeting(app.job, [], None)
    job, default = asked[0]
    assert default.startswith("미팅 ")
    rec = app.console_state()["recording"]
    assert rec["title"] == "일정 확인 중…" and rec["levels"]["sys"] >= 0
    # 이름을 정하기 전에 녹음을 끝내면 기다렸다가, 이름이 정해지면 처리 대기로
    app.stop_recording()
    assert jobs.Job.load(job.dir).status == "awaiting_meeting"
    app._set_meeting(job, winapp.manual_meeting("주간 회의"))
    loaded = jobs.Job.load(job.dir)
    assert loaded.status == "recorded" and loaded.data["meeting"]["title"] == "주간 회의"
    assert loaded.data["recording"]["duration_sec"] == 120


def test_short_recording_is_deleted(app):
    app.start_recording(meeting=winapp.manual_meeting("짧은 테스트"), mode="online")
    app.recorder.seconds = 5
    job_dir = app.job.dir
    app.stop_recording()
    assert not job_dir.exists()


def test_picks_latest_started_current_event(app):
    from datetime import datetime, timedelta

    now = datetime.now().astimezone()

    def ev(eid, start_min, end_min):
        return {"event_id": eid, "title": eid, "source": "calendar",
                "start": (now + timedelta(minutes=start_min)).isoformat(),
                "end": (now + timedelta(minutes=end_min)).isoformat(), "attendees": []}

    events = [ev("long", -50, 30), ev("new", -2, 40), ev("later", 90, 120)]
    assert app._current_event(events)["event_id"] == "new"
    app.start_recording(mode="inperson")
    app._resolve_meeting(app.job, events[:2], None)
    assert app.job.data["meeting"]["title"] == "new"


def test_team_messages(app):
    app._handle_console({"action": "set_team_email", "email": "team@example.com"})
    assert prefs.team() == ("team@example.com", True)
    app._handle_console({"action": "set_team_enabled", "on": False})
    assert prefs.team() == ("team@example.com", False)
    app.start_recording(meeting=winapp.manual_meeting("외부"), mode="online")
    app._handle_console({"action": "set_team_for_recording", "on": True})
    assert app.job.data["send_team"] is True
    assert app.console_state()["recording"]["team"]["on"] is True



def test_group_recipient_from_console(app):
    app._handle_console({"action": "add_recipient", "email": "#team-room a@example.com, b@example.com"})
    r = app.console_state()["recipients"]
    assert r["groups"] == [{"name": "#team-room", "emails": ["a@example.com", "b@example.com"]}]
    app._handle_console({"action": "add_recipient", "email": "me@example.com"})
    app._handle_console({"action": "toggle_recipient", "email": "#team-room", "on": True})
    assert prefs.recipients("")[1] == ["me@example.com", "#team-room"]
    # 녹음 중에는 이번 미팅에만: 그룹을 빼도 기본 선택은 그대로
    app.start_recording(meeting=winapp.manual_meeting("주간 회의"), mode="inperson")
    app._handle_console({"action": "toggle_recipient", "email": "#team-room", "on": False})
    assert "#team-room" not in app.job.data["recipients"] and "#team-room" in prefs.recipients("")[1]
    assert "#team-room" not in app.console_state()["recipients"]["known"]

def test_open_path_only_inside_output(app, monkeypatch, tmp_path):
    opened = []
    monkeypatch.setattr(winapp.osutil, "open_path", lambda p: opened.append(str(p)))
    outside = tmp_path / "secret.txt"
    outside.write_text("x")
    app._handle_console({"action": "open_path", "path": str(outside)})
    assert opened == []
