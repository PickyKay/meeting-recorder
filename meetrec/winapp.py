"""윈도우용 미팅 녹취 앱: 작업 표시줄 트레이 아이콘 + 콘솔 창 + 녹음 + 처리.

맥(app.py)과 같은 콘솔 화면(console.html)과 같은 처리(jobs.Worker: 전사 → 전사문 보관 → 메일)를 쓴다.
다른 점: 녹음은 WASAPI(winrec), 전사는 faster-whisper(CPU), 캘린더는 Google만, 창은 pywebview(WebView2).

스레드
- 메인: pywebview 창 (webview.start)
- 컨트롤러: 상태를 바꾸는 일은 모두 여기서 차례로 (콘솔 메시지·단축키·트레이 메뉴는 call()로 넘긴다) + 1초 주기 작업
- 트레이(pystray), 단축키, 처리(Worker)
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import socket
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from meetrec import __version__, callmode, devices, labels, notify as notify_mod, osutil, output, prefs, wincall, winicon, winrec
from meetrec.config import (
    CONFIG_PATH,
    CREDENTIALS_PATH,
    DATA_DIR,
    HISTORY_PATH,
    JOBS_DIR,
    LEARNED_LABELS_PATH,
    LOG_DIR,
    TOKEN_PATH,
    ensure_config_file,
    load_config,
    setup_environment,
)
from meetrec.display import meter as _meter, short_when as _short_when
from meetrec.gcal import console_meeting, find_current_events, list_events, manual_meeting
from meetrec.google_auth import AuthRequired, get_credentials, gmail_service, has_client_secret
from meetrec.jobs import PCM, PROCESSABLE, STEP_LABEL, Job, Worker, all_jobs, recover_interrupted
from meetrec.mailer import my_address
from meetrec.model import ModelDownload
from meetrec.notify import notify

log = logging.getLogger("winapp")

APP_TITLE = "미팅 녹취"
HTML_PATH = Path(__file__).with_name("console.html")


def _fmt_elapsed(sec: float) -> str:
    sec = int(sec or 0)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _existing(path: str | None) -> str:
    return path if path and Path(path).exists() else ""


class _Api:
    """화면(JS)에서 부르는 함수. window.pywebview.api.post(JSON 문자열)"""

    def __init__(self, app: "WinApp"):
        self._app = app

    def post(self, msg: str) -> bool:
        try:
            data = json.loads(msg)
        except (TypeError, ValueError):
            return False
        self._app.call(self._app._handle_console, data)
        return True


class WinApp:
    def __init__(self, background: bool = False):
        self.cfg = load_config()
        self.recorder: winrec.WasapiRecorder | None = None
        self.job: Job | None = None
        self.account = prefs.load().get("account", "")
        self.hotkey = None
        self.hotkey_label = ""
        self.window = None
        self.icon = None
        self._visible = not background
        self._page_ready = False
        self._quitting = False
        self._q: queue.Queue = queue.Queue()
        self._quit = threading.Event()
        self._tick = 0
        self._last_push = ""
        self._tray_state = ""
        self._events: list[dict] = []
        self._events_note = "불러오는 중…"
        self._events_loading = False
        self._toast: str | None = None
        self._select_key: str | None = None
        self._history_cache: tuple[float, list] = (0.0, [])
        self._devices: list[dict] = []
        self._devices_at = 0.0
        self._rec_audio: dict = {}
        self._console_mode = prefs.last_mode()
        self._mode_manual = False
        self._mode_cache: tuple[float, str, str, str] = (0.0, "inperson", "", "")
        self._preselect_pending = False
        self._warning: str | None = None
        self._stall_notified = False
        self._silent_notified = False
        self._mic_blocked_notified = False

        n = recover_interrupted()
        if n:
            log.info("중단된 녹음 %d건 복구", n)
        self.worker = Worker(on_change=lambda: self.call(self._on_worker_change))
        self.model = ModelDownload(self.cfg["whisper"]["model"], on_change=lambda: self.call(self.push_console))
        self.worker.model_download = self.model

    # ------------------------------------------------------------------ 스레드
    def call(self, fn, *args) -> None:
        """컨트롤러 스레드에서 fn(*args)를 실행한다 (상태 변경은 모두 여기서)."""
        self._q.put((fn, args))

    def _loop(self) -> None:
        next_tick = time.monotonic()
        last_wall = time.time()
        while not self._quit.is_set():
            try:
                fn, args = self._q.get(timeout=max(0.0, next_tick - time.monotonic()))
            except queue.Empty:
                fn, args = None, ()
            if fn is not None:
                try:
                    fn(*args)
                except Exception:
                    log.exception("처리 중 오류: %s", getattr(fn, "__name__", fn))
            if time.monotonic() >= next_tick:
                next_tick = time.monotonic() + 1.0
                now = time.time()
                if now - last_wall > 90:  # 시계가 크게 건너뜀 = 노트북이 잠자기에 들어갔다 깨어남
                    self._after_sleep(now - last_wall)
                last_wall = now
                try:
                    self.on_tick()
                except Exception:
                    log.exception("주기 작업 오류")

    # ------------------------------------------------------------------ 시작·종료
    def run(self) -> None:
        import webview

        threading.Thread(target=self._loop, name="controller", daemon=True).start()
        self._start_tray()
        notify_mod.set_handler(self._tray_notify)
        self.worker.start()
        self.call(self._post_launch)
        html = HTML_PATH.read_text(encoding="utf-8")
        self.window = webview.create_window(
            APP_TITLE, html=html, js_api=_Api(self), width=560, height=720, min_size=(420, 480),
            hidden=not self._visible,
        )
        self.window.events.closing += self._on_closing
        webview.start(gui="edgechromium", private_mode=True)
        self._quit.set()

    def _post_launch(self) -> None:
        log.info("앱 시작 (윈도우, 버전 %s)", __version__)
        try:
            from meetrec.winhotkey import GlobalHotKey

            self.hotkey = GlobalHotKey(self.cfg.get("hotkey") or "ctrl+alt+shift+r", lambda: self.call(self.on_toggle))
            self.hotkey.register()
            self.hotkey_label = self.hotkey.label
        except Exception as e:
            log.warning("단축키 등록 실패: %s", e)
            notify(APP_TITLE, f"단축키를 등록하지 못했어요 ({e}). 트레이 아이콘이나 콘솔에서 녹음하세요.")
        if self.model.state != "ready":  # 처음 실행: 받아쓰기 모델(약 1.6GB)을 미리 내려받는다
            self.model.start()
        threading.Thread(target=self._refresh_account, daemon=True).start()
        self._update_tray()
        if self._visible:
            self._on_console_opened()

    def on_quit(self) -> None:
        if self.recorder:
            self.stop_recording(reason="앱을 종료해 녹음을 저장했어요")
        self._quitting = True
        log.info("앱 종료")
        self.worker.stop()
        if self.hotkey:
            self.hotkey.unregister()
        if self.icon:
            self.icon.stop()
        if self.window:
            self.window.destroy()
        self._quit.set()

    # ------------------------------------------------------------------ 트레이
    def _start_tray(self) -> None:
        import pystray

        def label_toggle(_item):
            hk = f" ({self.hotkey_label})" if self.hotkey_label else ""
            return f"녹음 종료{hk}" if self.recorder else f"녹음 시작{hk}"

        menu = pystray.Menu(
            pystray.MenuItem("콘솔 열기", lambda: self.call(self.open_console), default=True),
            pystray.MenuItem(label_toggle, lambda: self.call(self.on_toggle)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Google 계정 연결…", lambda: self.call(self.on_connect_google)),
            pystray.MenuItem("로그 보기", lambda: osutil.open_path(LOG_DIR / "app.log")),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("종료", lambda: self.call(self.on_quit)),
        )
        self._icons = {k: winicon.draw(64, c) for k, c in (("idle", winicon.IDLE), ("rec", winicon.REC), ("busy", winicon.BUSY))}
        self.icon = pystray.Icon("MeetingRecorder", self._icons["idle"], APP_TITLE, menu)
        threading.Thread(target=self.icon.run, name="tray", daemon=True).start()

    def _tray_notify(self, title: str, message: str) -> None:
        if self.icon is not None:
            self.icon.notify(message[:250], title[:60])

    def _update_tray(self) -> None:
        if self.icon is None:
            return
        s = self.worker.summary()
        if self.recorder:
            state, tip = "rec", f"{APP_TITLE} — 녹음 중 {_fmt_elapsed(self.recorder.elapsed)}"
        elif s["current"]:
            state, tip = "busy", f"{APP_TITLE} — {s['current'][0]} {s['current'][1]}"
        else:
            state = "idle"
            tip = APP_TITLE + (f" — 재시도 대기 {s['failing']}건" if s["failing"] else "")
        try:
            if state != self._tray_state:
                self.icon.icon = self._icons[state]
                self._tray_state = state
                self.icon.update_menu()
            self.icon.title = tip[:120]
        except Exception:
            log.debug("트레이 갱신 실패", exc_info=True)

    def _on_worker_change(self) -> None:
        self._update_tray()
        self.push_console()

    # ------------------------------------------------------------------ 콘솔 창
    def _on_closing(self):
        """창의 X: 닫지 않고 숨긴다 (트레이에서 계속 동작)."""
        if self._quitting:
            return True
        self._visible = False
        try:
            self.window.hide()
        except Exception:
            log.debug("창 숨기기 실패", exc_info=True)
        return False

    def _show_window(self) -> None:
        if self.window is None:
            return
        self._visible = True
        try:
            self.window.show()
            self.window.restore()
        except Exception:
            log.debug("창 보이기 실패", exc_info=True)

    def open_console(self) -> None:
        self._show_window()
        self._on_console_opened()

    def _on_console_opened(self) -> None:
        log.info("콘솔 열기")
        if self.worker.paused or self.worker.summary()["gave_up"]:
            self.worker.retry_all_now()
        self._preselect_pending = True
        self._mode_manual = False
        self._preselect_current_event()
        self._refresh_events()
        self.push_console(force=True)

    def push_console(self, force: bool = False) -> None:
        if self.window is None or not self._page_ready or not self._visible:
            return
        try:
            s = json.dumps(self.console_state(), ensure_ascii=False)
        except Exception:
            log.exception("콘솔 상태 만들기 실패")
            return
        if s == self._last_push and not force:
            return
        self._last_push = s
        try:
            self.window.evaluate_js(f"window.render({s})")
        except Exception:
            log.debug("콘솔 갱신 실패", exc_info=True)

    # ------------------------------------------------------------------ 주기 작업
    def on_tick(self) -> None:
        self._tick += 1
        if self.recorder:
            if self._tick % 2 == 0:
                self._watch_recording()
            self._update_tray()
        elif self._tick % 10 == 0:
            self._update_tray()
        if self._visible and self._page_ready:
            if self._tick % 120 == 0:
                self._refresh_events()
            self.push_console()

    def _after_sleep(self, gap: float) -> None:
        log.info("잠자기에서 깨어남 (%.0f초)", gap)
        if self.recorder:
            self.stop_recording(reason="노트북을 닫아 녹음을 종료했어요")

    def _watch_recording(self) -> None:
        rec = self.recorder
        if rec is None:
            return
        if self._tick % 10 == 0:
            self._detect_call_during_recording()
        if self._tick % 6 == 0 and rec.output_changed():
            log.info("출력 기기가 바뀌어 새 기기로 다시 연결")
            rec.restart_stream()
        if rec.stalled_for > 4:
            if rec.restart_stream():
                self._warning = None
                if rec.restarts_without_audio >= 3:
                    self._warning = "녹음에 소리가 들어오지 않고 있어요. 녹음을 종료하고 다시 시작해 주세요."
                    if not self._silent_notified:
                        log.warning("녹음 장치를 %d번 다시 열어도 소리가 들어오지 않음", rec.restarts_without_audio)
                        notify(APP_TITLE, self._warning)
                        self._silent_notified = True
                elif not self._stall_notified and rec.got_audio:
                    notify(APP_TITLE, "녹음이 잠깐 끊겨 다시 연결했어요. 녹음은 계속됩니다.")
                    self._stall_notified = True
            else:
                self._warning = "마이크에 연결하지 못하고 있어요. 마이크 연결을 확인해 주세요."
        # 윈도우 마이크 권한이 꺼져 있으면 마이크가 계속 완전한 무음(0)을 준다
        if rec.elapsed > 12 and rec.got_audio and rec.mic_peak == 0 and not self._mic_blocked_notified:
            self._warning = ("마이크 소리가 전혀 들어오지 않아요. 윈도우 설정 → 개인 정보 및 보안 → 마이크에서 "
                             "'마이크 액세스'와 '데스크톱 앱이 마이크에 액세스하도록 허용'을 켜 주세요.")
            notify(APP_TITLE, self._warning)
            self._mic_blocked_notified = True
        elif self._mic_blocked_notified and rec.mic_peak > 0 and self._warning and "마이크 소리" in self._warning:
            self._warning = None

    def _detect_call_during_recording(self) -> None:
        job = self.job
        info = (job.data.get("recording") or {}) if job else {}
        if job is None or info.get("mode") == "online":
            return
        apps = callmode.call_apps(wincall.mic_users())
        if apps:
            info["mode"] = "online"
            info["mode_detected"] = ", ".join(apps)
            job.save()
            log.info("녹음 중 화상회의 감지 → 비대면으로 바꿈: %s", info["mode_detected"])

    def _detect_mode(self, fresh: bool = False) -> tuple[str, str]:
        now = time.monotonic()
        if fresh or now - self._mode_cache[0] > 3.0:
            users = None if self.recorder else wincall.mic_users()
            mode, reason = callmode.detect(users)
            self._mode_cache = (now, mode, reason, callmode.short_reason(users))
        return self._mode_cache[1], self._mode_cache[2]

    # ------------------------------------------------------------------ 계정·일정
    def _refresh_account(self) -> None:
        if not TOKEN_PATH.exists():
            return
        try:
            email = my_address(gmail_service(get_credentials(interactive=False)))
        except Exception as e:
            log.info("계정 주소 확인 실패: %s", e)
            return
        if email and email != self.account:
            self.account = email
            data = prefs.load()
            data["account"] = email
            prefs.save(data)
        self.call(self.push_console)

    def _default_recipients(self) -> list[str]:
        my = (self.cfg.get("my_email") or "").strip().lower()
        return prefs.recipients(my or self.account)[1]

    def _calendar_source(self) -> str:
        return "google" if output.google_connected() else "none"

    def _refresh_events(self) -> None:
        if self._events_loading:
            return
        if self._calendar_source() == "none":
            self._events, self._events_note = [], ""
            return
        self._events_loading = True

        def work():
            events, note = None, ""
            try:
                cfg = load_config()
                now = datetime.now().astimezone()
                end = now.replace(hour=23, minute=59, second=59)
                if (end - now).total_seconds() < 3 * 3600:
                    end = now + timedelta(hours=3)
                events = list_events(get_credentials(interactive=False), cfg, now - timedelta(hours=1), end)
                events = [m for m in events if datetime.fromisoformat(m["end"].replace("Z", "+00:00")) > now]
                learned = labels.load_learned(LEARNED_LABELS_PATH)
                for m in events:
                    m["_labels"] = (
                        labels.full_label_names(labels.classify(m, cfg, self.account, dict(learned)), cfg)[1:]
                        if labels.per_client(cfg) else []
                    )
            except AuthRequired:
                note = "Google 계정을 다시 연결해 주세요"
            except Exception as e:
                log.warning("일정 목록 조회 실패: %s", e)
                note = "일정을 불러오지 못했어요"
            self.call(self._set_events, events, note)

        threading.Thread(target=work, daemon=True).start()

    def _set_events(self, events: list | None, note: str) -> None:
        self._events_loading = False
        if events is not None:
            self._events = events
        self._events_note = note
        self._preselect_current_event()
        self.push_console()

    def _current_event(self, events: list[dict] | None = None) -> dict | None:
        """지금 진행 중이거나 곧 시작하는 일정 (여럿이면 가장 최근에 시작한 것)."""
        now = datetime.now().astimezone()
        soon = now + timedelta(minutes=int(self.cfg["calendar"].get("lookahead_minutes", 10)))
        best = None
        for m in events if events is not None else self._events:
            st = datetime.fromisoformat(m["start"].replace("Z", "+00:00")).astimezone()
            en = datetime.fromisoformat(m["end"].replace("Z", "+00:00")).astimezone()
            if st <= soon and en > now and (best is None or st > best[0]):
                best = (st, m)
        return best[1] if best else None

    def _preselect_current_event(self) -> None:
        if not self._preselect_pending or self.recorder or not self._events:
            return
        self._preselect_pending = False
        m = self._current_event()
        if m:
            self._select_key = f"cal:{m['event_id']}"

    def _console_meeting(self, key: str) -> dict | None:
        if key.startswith("cal:"):
            m = next((e for e in self._events if e.get("event_id") == key[4:]), None)
            return {k: v for k, v in m.items() if not k.startswith("_")} if m else None
        if key.startswith("con:"):
            m = next((x for x in prefs.meetings() if x.get("id") == key[4:]), None)
            return console_meeting(m["title"], m.get("attendees") or [], key[4:]) if m else None
        return None

    def _preview_labels(self, meeting: dict) -> list[str]:
        if not labels.per_client(self.cfg):
            return []
        learned = labels.load_learned(LEARNED_LABELS_PATH)
        return labels.full_label_names(labels.classify(meeting, self.cfg, self.account, dict(learned)), self.cfg)[1:]

    # ------------------------------------------------------------------ 기기
    def _audio_devices(self, max_age: float = 3.0) -> list[dict]:
        now = time.monotonic()
        if self.recorder is None and now - self._devices_at > max_age:  # 녹음 중엔 장치 목록을 다시 읽지 않는다
            try:
                self._devices = winrec.list_devices()
            except Exception as e:
                log.warning("오디오 기기 목록 실패: %s", e)
            self._devices_at = now
        return self._devices

    def _resolve_audio(self, mode: str, fresh: bool = False) -> dict:
        return devices.resolve(self._audio_devices(0 if fresh else 3.0), prefs.audio_choice(mode),
                               (self.cfg.get("mic_device") or "").strip())

    # ------------------------------------------------------------------ 콘솔 상태
    def _history(self) -> list[dict]:
        try:
            mtime = HISTORY_PATH.stat().st_mtime
        except FileNotFoundError:
            return []
        if mtime != self._history_cache[0]:
            rows = []
            for line in HISTORY_PATH.read_text(encoding="utf-8").splitlines()[-30:]:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
            self._history_cache = (mtime, rows)
        return self._history_cache[1]

    def _job_rows(self) -> list[dict]:
        def when(iso):
            try:
                return _short_when(datetime.fromisoformat(iso).astimezone())
            except Exception:
                return ""

        def dur(sec):
            return _fmt_elapsed(sec) if sec else ""

        rows = []
        current_id = self.worker.current_id
        for job in sorted(all_jobs(), key=lambda j: j.id, reverse=True):
            d = job.data
            rec = d.get("recording") or {}
            meeting = d.get("meeting") or {}
            st = job.status
            error = ""
            if self.job and job.id == self.job.id:
                status, tone = "녹음 중", "rec"
            elif st == "awaiting_meeting":
                status, tone = "미팅 이름 확인 중", "muted"
            elif st in PROCESSABLE and job.id == current_id:
                status, tone = STEP_LABEL.get(st, "처리 중"), "busy"
            elif st in PROCESSABLE and d.get("gave_up"):
                status, tone = "자동 재시도 멈춤", "error"
                error = str(d.get("last_error") or "")[:200]
            elif st in PROCESSABLE and d.get("last_error"):
                status, tone = f"재시도 대기 ({d.get('auto_retries', d.get('attempts', 0))}회째)", "error"
                error = str(d.get("last_error"))[:200]
            else:
                status, tone = "처리 대기", "muted"
            elapsed = self.recorder.elapsed if (self.job and job.id == self.job.id and self.recorder) else rec.get("duration_sec")
            rows.append({
                "when": when(rec.get("started_at") or d.get("created_at")),
                "title": meeting.get("title") or "(미팅 확인 중)",
                "duration": dur(elapsed),
                "labels": [n.split("/", 1)[1] for n in (d.get("label_names") or []) if "/" in n],
                "recipients": d.get("sent_to") or d.get("recipients") or [],
                "status": status, "tone": tone, "error": error, "link": "",
                "transcript": _existing(d.get("archived_transcript")),
            })
        for h in reversed(self._history()):
            mids = [m for m in (h.get("message_ids") or []) if m]
            acct = h.get("account") or self.account
            link = f"https://mail.google.com/mail/?authuser={acct}#all/{mids[0]}" if mids and acct else ""
            folder = h.get("folder") or ""
            if folder and not Path(folder).exists():
                folder = ""
            status = ("발송 완료" + (f" ({len(mids)}통)" if len(mids) > 1 else "")) if mids else "저장 완료"
            rows.append({
                "when": when(h.get("sent_at")),
                "title": h.get("title") or "",
                "duration": dur(h.get("duration_sec")),
                "labels": [n.split("/", 1)[1] for n in (h.get("labels") or []) if "/" in n],
                "recipients": h.get("recipients") or ([] if mids else ["내 PC 폴더"]),
                "status": status, "tone": "ok", "error": "", "link": link, "folder": folder,
                "transcript": _existing(h.get("transcript")),
            })
        return rows[:25]

    def console_state(self) -> dict:
        s = self.worker.summary()
        my = (self.cfg.get("my_email") or "").strip().lower() or self.account
        known, selected = prefs.recipients(my)
        recording = None
        if self.recorder and self.job:
            meeting = self.job.data.get("meeting")
            job_recipients = self.job.data.get("recipients") or selected
            for e in job_recipients:
                if e not in known and not e.startswith("#"):
                    known.append(e)
            selected = job_recipients
            source_label = {"calendar": "캘린더 일정", "console": "콘솔에서 만든 미팅", "manual": "직접 입력"}
            team_email, team_on = prefs.team()
            choice = self.job.data.get("send_team")
            rinfo = self.job.data.get("recording") or {}
            lv_sys, lv_mic = self.recorder.levels()
            recording = {
                "title": meeting["title"] if meeting else "일정 확인 중…",
                "resolved": bool(meeting),
                "source_label": source_label.get((meeting or {}).get("source"), "확인 중"),
                "labels": self._preview_labels(meeting) if meeting else [],
                "attendees_text": ", ".join(a["email"] for a in (meeting or {}).get("attendees", [])[:8]),
                "elapsed": self.recorder.elapsed,
                "started": datetime.fromisoformat(rinfo["started_at"]).strftime("%H:%M"),
                "team": {"email": team_email, "external": labels.is_external(meeting, self.cfg, self.account or my),
                         "on": team_on if choice is None else bool(choice)},
                "mode": rinfo.get("mode") or "inperson",
                "mode_detected": rinfo.get("mode_detected") or "",
                "mic": self._rec_audio.get("input") or rinfo.get("mic") or "",
                "levels": {"sys": _meter(lv_sys), "mic": _meter(lv_mic)},
            }
        events = []
        now = datetime.now().astimezone()
        for m in self._events:
            st = datetime.fromisoformat(m["start"].replace("Z", "+00:00")).astimezone()
            en = datetime.fromisoformat(m["end"].replace("Z", "+00:00")).astimezone()
            events.append({
                "key": f"cal:{m['event_id']}", "title": m["title"], "time": f"{st:%H:%M}–{en:%H:%M}",
                "attendees": len(m.get("attendees") or []), "labels": m.get("_labels") or [], "now": st <= now < en,
            })
        console_meetings = []
        for m in prefs.meetings():
            cm = console_meeting(m["title"], m.get("attendees") or [], m["id"])
            console_meetings.append({
                "key": f"con:{m['id']}", "id": m["id"], "title": m["title"], "attendees": m.get("attendees") or [],
                "labels": self._preview_labels(cm), "created": (m.get("created_at") or "")[5:10].replace("-", "/"),
            })
        mode_reason = ""
        if self.recorder and self.job:
            mode = self.job.data["recording"].get("mode", self._console_mode)
        elif self._mode_manual:
            mode = self._console_mode
        else:
            mode, mode_reason = self._detect_mode()
            self._console_mode = mode
        audio = self._resolve_audio(mode)
        state = {
            "platform": "windows",
            "computer": osutil.COMPUTER,
            "mode": mode,
            "mode_auto": not self._mode_manual and not self.recorder,
            "mode_reason": mode_reason,
            "mode_hint": self._mode_cache[3] if not self._mode_manual and not self.recorder else "",
            "warning": self._warning,
            "volume": None,
            "audio": {
                "inputs": [{"uid": d["uid"], "name": d["name"], "builtin": devices.is_builtin(d)} for d in audio["inputs"]],
                "outputs": [],
                "input": (audio["input"] or {}).get("uid", ""),
                "output": "",
                "notes": audio["notes"],
                "in_use": self._rec_audio if self.recorder else None,
            },
            "hotkey": self.hotkey_label,
            "can_record": True,
            "recording": recording,
            "processing": f"{s['current'][0]} · {s['current'][1]}" if s["current"] else "",
            "meetings": {"events": events, "events_note": self._events_note, "console": console_meetings},
            "recipients": {"known": known, "selected": selected, "groups": prefs.groups()},
            "team": dict(zip(("email", "enabled"), prefs.team())),
            "jobs": self._job_rows(),
            "failing": s["failing"],
            "gave_up": s["gave_up"],
            "label_root": self.cfg["labels"]["root"],
            "per_client": labels.per_client(self.cfg),
            "account": my,
            "google": output.google_connected(),
            "delivery": output.resolve_delivery(self.cfg),
            "output_dir": str(output.output_dir(self.cfg)),
            "archive_dir": str(output.archive_dir(self.cfg)) if output.archive_enabled(self.cfg) else "",
            "calendar": {"source": self._calendar_source(), "mac_status": ""},
            "capture": "wasapi",
            "model": {"state": self.model.state, "percent": self.model.percent if self.model.state == "downloading" else 100,
                      "error": self.model.error},
            "capture_permission": "granted",
        }
        if self._toast:
            state["toast"], self._toast = self._toast, None
        if self._select_key:
            state["select_key"], self._select_key = self._select_key, None
        return state

    # ------------------------------------------------------------------ 콘솔 메시지
    def on_console_message(self, msg: dict) -> None:
        self.call(self._handle_console, msg)

    def _handle_console(self, msg: dict) -> None:
        action = msg.get("action")
        if action == "js_error":
            log.warning("콘솔 화면 오류: %s (줄 %s)", msg.get("message"), msg.get("line"))
            return
        log.info("콘솔: %s", action)
        if action == "ready":
            self._page_ready = True
        elif action == "start":
            if not self.recorder:
                key = str(msg.get("key") or "auto")
                meeting = None if key == "auto" else self._console_meeting(key)
                if key != "auto" and meeting is None:
                    self._toast = "고른 미팅을 찾지 못했어요. 다시 골라 주세요."
                else:
                    mode = str(msg.get("mode") or self._console_mode)
                    self.start_recording(meeting=meeting, mode=mode if mode in prefs.MODES else None)
        elif action == "stop":
            if self.recorder:
                self.stop_recording()
        elif action == "create_meeting":
            title = str(msg.get("title") or "").strip()
            if title:
                m = prefs.add_meeting(title, prefs.parse_emails(str(msg.get("attendees") or "")))
                self._select_key = f"con:{m['id']}"
                self._toast = f"'{title}' 미팅을 만들었어요"
        elif action == "set_audio":
            kind, uid = str(msg.get("kind") or ""), str(msg.get("uid") or "")
            dev = next((d for d in self._audio_devices() if d["uid"] == uid), None)
            if dev and kind == "input":
                prefs.set_audio_choice(kind, uid, dev["name"], self._console_mode)
                if self.recorder:
                    self._toast = "녹음 중에는 바뀌지 않아요. 다음 녹음부터 이 마이크를 써요."
        elif action == "set_mode":
            mode = str(msg.get("mode") or "")
            if mode in prefs.MODES and not self.recorder:
                self._console_mode = mode
                self._mode_manual = True
                prefs.set_last_mode(mode)
        elif action == "auto_mode":
            self._mode_manual = False
        elif action == "refresh_audio":
            self._audio_devices(max_age=0)
        elif action == "delete_meeting":
            prefs.delete_meeting(str(msg.get("id") or ""))
        elif action in ("toggle_recipient", "add_recipient"):
            email = str(msg.get("email") or "").strip().lower()
            if action == "add_recipient" and email.startswith("#"):  # '#채널 a@x, b@y' → 그룹 저장
                g = prefs.add_group_text(email)
                self._toast = f"{g['name']} 그룹 저장 ({len(g['emails'])}명)" if g \
                    else "'#채널이름' 뒤에 메일 주소들을 붙여 넣어 주세요"
            elif not prefs.is_recipient(email):
                self._toast = "메일 주소 형식이 아니에요"
            else:
                prefs.add_recipient(email)
                on = bool(msg.get("on", True)) if action == "toggle_recipient" else True
                cur = list(self.job.data.get("recipients") or self._default_recipients()) if (self.recorder and self.job) \
                    else self._default_recipients()
                cur = [e for e in cur if e != email] + ([email] if on else [])
                if not cur:
                    self._toast = "받는 메일은 하나 이상 골라야 해요"
                elif self.recorder and self.job:
                    self.job.data["recipients"] = cur
                    self.job.save()
                else:
                    prefs.set_default_recipients(cur)
        elif action == "set_team_email":
            email = str(msg.get("email") or "").strip().lower()
            if prefs.set_team_email(email):
                self._toast = f"외부 미팅 전사문을 {email}에도 보내요" if email else "팀 계정 발송을 껐어요"
            else:
                self._toast = "메일 주소 형식이 아니에요"
        elif action == "set_team_enabled":
            prefs.set_team_enabled(bool(msg.get("on")))
        elif action == "set_team_for_recording":
            if self.recorder and self.job:
                self.job.data["send_team"] = bool(msg.get("on"))
                self.job.save()
        elif action == "remove_recipient":
            email = str(msg.get("email") or "")
            if self.recorder and self.job and email in (self.job.data.get("recipients") or []):
                rest = [e for e in self.job.data["recipients"] if e != email]
                if rest:
                    self.job.data["recipients"] = rest
                    self.job.save()
            prefs.remove_recipient(email)
        elif action == "retry":
            self.worker.retry_all_now()
            notify(APP_TITLE, "대기 중인 작업을 다시 시도합니다.")
        elif action == "connect_calendar":
            self.on_connect_google()
        elif action == "open_path":
            path = str(msg.get("path") or "")
            if output.is_inside_output(path, self.cfg) and Path(path).exists():
                osutil.open_path(path)
        elif action == "open":
            what = msg.get("what")
            if what in ("output", "archive"):
                d = output.output_dir(self.cfg) if what == "output" else output.archive_dir(self.cfg)
                d.mkdir(parents=True, exist_ok=True)
                osutil.open_path(d)
            elif what == "google":
                self.on_connect_google()
            elif what == "config":
                ensure_config_file()
                osutil.open_text(CONFIG_PATH)
            elif what == "jobs":
                JOBS_DIR.mkdir(parents=True, exist_ok=True)
                osutil.open_path(JOBS_DIR)
            elif what == "log":
                osutil.open_path(LOG_DIR / "app.log")
        elif action == "open_url":
            url = str(msg.get("url") or "")
            if url.startswith(("https://mail.google.com/", "https://calendar.google.com/")):
                osutil.open_url(url)
        self.push_console(force=True)

    # ------------------------------------------------------------------ 녹음
    def on_toggle(self) -> None:
        if self.recorder:
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self, meeting: dict | None = None, mode: str | None = None) -> None:
        if self.recorder:
            return
        cfg = load_config()
        self.cfg = cfg
        mode = mode if mode in prefs.MODES else self._detect_mode(fresh=True)[0]  # 단축키: 지금 화상회의 중인지로
        prefs.set_last_mode(mode)
        audio = self._resolve_audio(mode, fresh=True)
        for note in audio["notes"]:
            notify(APP_TITLE, note)
        job = Job.create()
        rec = winrec.WasapiRecorder(job.file(PCM), (audio["input"] or {}).get("uid", ""), cfg.get("mix") or {})
        try:
            rec.start()
        except Exception as e:
            log.exception("녹음 시작 실패")
            job.delete()
            notify("녹음을 시작할 수 없어요", str(e)[:200])
            self._toast = f"녹음을 시작할 수 없어요: {e}"
            return
        job.data["recording"].update(
            started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            samplerate=rec.samplerate,
            channels=rec.channels,
            device="wasapi",
            mic=rec.mic_used,
            listen=rec.output_used,
            mode=mode,
            capture="wasapi",
        )
        self._rec_audio = {"input": rec.mic_used, "output": rec.output_used}
        job.data["recipients"] = self._default_recipients()
        if meeting:
            job.data["meeting"] = meeting
        job.save()
        self.recorder, self.job = rec, job
        self._warning = None
        log.info("녹음 시작: %s (%s 미팅, 마이크 %s, 스피커 %s)", meeting["title"] if meeting else "(일정 확인 중)",
                 callmode.MODE_LABEL.get(mode, mode), rec.mic_used, rec.output_used or "-")
        if meeting:
            notify("녹음 중", meeting["title"])
        else:
            threading.Thread(target=self._lookup_meeting, args=(job, cfg), daemon=True).start()
        self._update_tray()
        self.push_console(force=True)

    def _lookup_meeting(self, job: Job, cfg: dict) -> None:
        events, err = [], None
        try:
            if self._calendar_source() == "google":
                events = find_current_events(get_credentials(interactive=False), cfg)
        except Exception as e:
            log.warning("캘린더 조회 실패: %s", e)
            err = str(e)
        self.call(self._resolve_meeting, job, events, err)

    def _resolve_meeting(self, job: Job, events: list, err: str | None) -> None:
        if err:
            notify(APP_TITLE, f"캘린더를 확인하지 못했어요: {err[:100]}")
        meeting = None
        if events:
            meeting = events[0] if len(events) == 1 else (self._current_event(events) or events[0])
        if meeting is not None:
            self._set_meeting(job, meeting)
            return
        started = datetime.fromisoformat(job.data["recording"]["started_at"])
        self._ask_meeting_name(job, f"미팅 {started:%H:%M}")

    def _ask_meeting_name(self, job: Job, default: str) -> None:
        """캘린더에 일정이 없으면 콘솔 창에서 미팅 이름을 묻는다. 답이 없으면 기본 이름."""

        def work():
            name = None
            try:
                self.call(self._show_window)
                for _ in range(50):  # 화면이 준비될 때까지 (최대 5초)
                    if self._page_ready:
                        break
                    time.sleep(0.1)
                name = self.window.evaluate_js(
                    f"prompt({json.dumps('캘린더에 일정이 없어요. 미팅 이름을 입력해 주세요.')}, {json.dumps(default)})"
                )
            except Exception:
                log.debug("미팅 이름 묻기 실패", exc_info=True)
            name = str(name or "").strip() or default
            self.call(self._set_meeting, job, manual_meeting(name))

        threading.Thread(target=work, daemon=True).start()

    def _set_meeting(self, job: Job, meeting: dict) -> None:
        if not job.dir.exists():
            return
        job.data["meeting"] = meeting
        job.save()
        log.info("미팅 확정: %s (%s)", meeting["title"], meeting["source"])
        if job.status == "awaiting_meeting":  # 이름을 정하기 전에 녹음이 이미 끝난 경우
            job.set_status("recorded")
            self.worker.wake()
        elif self.job is job:
            notify("녹음 중", meeting["title"])
        self.push_console()

    def stop_recording(self, reason: str = "") -> None:
        rec, job = self.recorder, self.job
        self.recorder, self.job = None, None
        self._warning = None
        self._stall_notified = self._silent_notified = self._mic_blocked_notified = False
        if rec is None or job is None:
            return
        try:
            duration = rec.stop()
        except Exception as e:
            log.exception("녹음 종료 중 오류")
            notify(APP_TITLE, f"녹음 저장 중 오류: {e}")
            pcm = job.file(PCM)
            duration = (pcm.stat().st_size / 2 / rec.samplerate) if pcm.exists() else 0
        min_sec = float(self.cfg.get("min_duration_sec", 30))
        if duration < min_sec:
            job.delete()
            log.info("%d초 미만 녹음이라 발송하지 않고 삭제", int(min_sec))
            notify(APP_TITLE, f"{int(min_sec)}초 미만 녹음이라 저장하지 않고 지웠어요.")
        else:
            job.data["recording"].update(
                ended_at=datetime.now().astimezone().isoformat(timespec="seconds"),
                duration_sec=duration,
                audio_check={
                    "system_peak": rec.system_peak,
                    "mic_peak": rec.mic_peak,
                    "system_channels": bool(rec._sys_idx),
                    "mic_channels": True,
                    "overflows": rec.overflows,
                },
            )
            if job.data.get("meeting"):
                job.set_status("recorded")
                self.worker.wake()
                notify("녹음 종료", f"{reason + ' — ' if reason else ''}{job.title} ({_fmt_elapsed(duration)}) 전사 후 보내요.")
            else:
                job.set_status("awaiting_meeting")
            log.info("녹음 종료: %s (%.0f초)", job.title, duration)
        self._update_tray()
        self.push_console(force=True)

    # ------------------------------------------------------------------ Google 연결
    def on_connect_google(self) -> None:
        """Google 계정 연결: (처음이면) 연결 파일을 고르고 브라우저에서 승인한다. 창 대화상자는 별도 스레드에서."""
        self.call(self._show_window)

        def work():
            try:
                import webview

                if not has_client_secret():
                    kind = getattr(getattr(webview, "FileDialog", None), "OPEN", None) or webview.OPEN_DIALOG
                    picked = self.window.create_file_dialog(kind, file_types=("Google 연결 파일 (*.json)",))
                    if not picked:
                        return
                    path = picked[0] if isinstance(picked, (list, tuple)) else picked
                    try:
                        data = json.loads(Path(path).read_text(encoding="utf-8"))
                    except Exception:
                        self.call(self._set_toast, "파일을 읽을 수 없어요. 받은 Google 연결 파일(.json)을 골라 주세요.")
                        return
                    if "installed" not in data:
                        self.call(self._set_toast, "Google 연결 파일이 아니에요. '데스크톱 앱'용 파일을 골라 주세요.")
                        return
                    DATA_DIR.mkdir(parents=True, exist_ok=True)
                    shutil.copy(path, CREDENTIALS_PATH)
                elif TOKEN_PATH.exists():
                    if not self.window.create_confirmation_dialog("Google 계정 다시 연결", "기존 연결을 지우고 다시 승인할까요?"):
                        return
                    TOKEN_PATH.unlink(missing_ok=True)
                notify(APP_TITLE, "브라우저에서 Google 계정을 고르고 권한을 허용해 주세요.")
                creds = get_credentials(interactive=True)
                email = my_address(gmail_service(creds))
                notify("Google 계정 연결 완료", email)
                self.worker.retry_all_now()
                self._refresh_account()
                self.call(self._refresh_events)
            except Exception as e:
                log.exception("Google 연결 실패")
                notify("Google 계정 연결 실패", str(e)[:150])
            self.call(self.push_console, True)

        threading.Thread(target=work, daemon=True).start()

    def _set_toast(self, text: str) -> None:
        self._toast = text
        self.push_console(force=True)


# ---------------------------------------------------------------------- 실행
def _single_instance(on_show) -> bool:
    """이미 실행 중이면 그 앱의 콘솔을 띄우고 False. 처음이면 신호를 받을 준비를 하고 True."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    port_file = DATA_DIR / "instance.port"
    try:
        port = int(port_file.read_text().strip())
        with socket.create_connection(("127.0.0.1", port), timeout=1) as s:
            s.sendall(b"show\n")
        return False
    except (OSError, ValueError):
        pass
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    port_file.write_text(str(srv.getsockname()[1]))

    def serve():
        while True:
            try:
                conn, _ = srv.accept()
                with conn:
                    if conn.recv(16).startswith(b"show"):
                        on_show()
            except OSError:
                return

    threading.Thread(target=serve, name="single-instance", daemon=True).start()
    return True


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    setup_environment()
    background = "--background" in argv  # 윈도우를 켤 때 자동 실행: 창 없이 트레이에서 시작
    holder: dict = {}
    if not _single_instance(lambda: holder["app"].call(holder["app"].open_console) if "app" in holder else None):
        return 0
    try:
        app = WinApp(background=background)
        holder["app"] = app
        app.run()
    except Exception:
        log.exception("앱 실행 실패")
        raise
    return 0
