"""미팅 녹취 메뉴바 앱 진입점."""

from __future__ import annotations

import fcntl
import functools
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import objc
import rumps
import rumps.rumps as _rumps_impl
from AppKit import NSApplication, NSMenu, NSMenuItem, NSPasteboard, NSPasteboardTypeString
from Foundation import NSObject
from PyObjCTools import AppHelper

from meetrec import appicon, audiodev, callmode, devices, dialogs, i18n, jobs, labels, maccal, output, output_switch, prefs
from meetrec.display import meter as _meter, short_when as _short_when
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
from meetrec.gcal import console_meeting, find_current_events, list_events, manual_meeting
from meetrec.google_auth import AuthRequired, get_credentials, gmail_service, has_client_secret
from meetrec.hotkey import GlobalHotKey
from meetrec import transcribe
from meetrec.jobs import PCM, PROCESSABLE, Job, Worker, all_jobs, recover_interrupted
from meetrec.mailer import my_address
from meetrec.model import ModelDownload
from meetrec.notify import notify
from meetrec.recorder import DeviceNotFound, Recorder, find_input_device
from meetrec.taprecorder import TapRecorder
from meetrec.taprecorder import supported as tap_supported
from meetrec.i18n import t

log = logging.getLogger("app")

_APP = None  # 실행 중인 MeetingRecorderApp (Dock 이벤트를 넘겨주기 위해)
_ACTIONS: dict = {}  # Dock 메뉴·앱 메뉴 항목 → 콜백


@functools.lru_cache(maxsize=1)
def _claude_available() -> bool:
    """Finder에서 실행한 앱의 짧은 PATH도 보완해 Claude Code 설치를 확인한다."""
    paths = (os.environ.get("PATH") or "").split(os.pathsep)
    for path in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")):
        if path not in paths:
            paths.append(path)
    return bool(shutil.which("claude", path=os.pathsep.join(path for path in paths if path)))


class MeetRecAppDelegate(_rumps_impl.NSApp):
    """rumps의 NSApplication 델리게이트에 Dock 동작을 더한다."""

    @objc.typedSelector(b"Z@:@Z")
    def applicationShouldHandleReopen_hasVisibleWindows_(self, sender, has_windows):
        # 이미 실행 중일 때 Dock 아이콘을 클릭하면 불린다.
        if _APP is not None:
            AppHelper.callAfter(_APP.on_dock_click)
        return True

    @objc.typedSelector(b"@@:@")
    def applicationDockMenu_(self, sender):
        return _APP.dock_menu() if _APP is not None else None

    @objc.typedSelector(b"v@:@")
    def applicationDidBecomeActive_(self, notification):
        # 사용자가 앱을 다시 열었을 때(Dock·창 클릭) 멈춰 둔 처리를 이어서 한다.
        if _APP is not None:
            AppHelper.callAfter(_APP.resume_processing, t("앱을 다시 열었어요", "The app was reopened"))

    @objc.typedSelector(b"Q@:@")
    def applicationShouldTerminate_(self, sender):
        # Dock 우클릭 → 종료 등 어떤 경로로 끝나든 녹음을 저장하고 출력 기기를 되돌린다.
        if _APP is not None:
            _APP.prepare_quit()
        return 1  # NSTerminateNow


_rumps_impl.NSApp = MeetRecAppDelegate  # App.run()이 이 클래스로 델리게이트를 만든다


class MenuTarget(NSObject):
    @objc.typedSelector(b"v@:@")
    def runAction_(self, sender):
        cb = _ACTIONS.get(sender.representedObject())
        if cb:
            AppHelper.callAfter(cb)

ICON_IDLE = "🎙"
ICON_REC = "🔴"
ICON_BUSY = "⏳"
ICON_WARN = "⚠️"


def _fmt_elapsed(sec: float) -> str:
    sec = int(sec)
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _existing(path: str | None) -> str:
    """파일이 아직 있으면 그 경로, 옮기거나 지웠으면 빈 문자열."""
    return path if path and Path(path).exists() else ""


def _channels(chs) -> str:
    chs = list(chs or [])
    return ", ".join(str(c) for c in chs) if len(chs) <= 2 else f"{chs[0]}–{chs[-1]}"


def _display_asleep() -> bool:
    """화면이 꺼져 있으면 True (노트북을 닫았거나 잠자기 중 잠깐 깬 상태)."""
    try:
        import Quartz

        return bool(Quartz.CGDisplayIsAsleep(Quartz.CGMainDisplayID()))
    except Exception:
        return False


def _event_label(m: dict) -> str:
    s = datetime.fromisoformat(m["start"].replace("Z", "+00:00")).astimezone()
    e = datetime.fromisoformat(m["end"].replace("Z", "+00:00")).astimezone()
    return t(
        f"{s:%H:%M}–{e:%H:%M}  {m['title']}  (참석자 {len(m['attendees'])}명)",
        f"{s:%H:%M}–{e:%H:%M}  {m['title']}  ({len(m['attendees'])} attendees)",
    )


class MeetingRecorderApp(rumps.App):
    def __init__(self):
        super().__init__("MeetingRecorder", title=ICON_IDLE, quit_button=None)
        self.cfg = load_config()
        self.recorder: Recorder | None = None
        self.job: Job | None = None
        self.live = None
        self.prev_output: str | None = None
        self.hotkey: GlobalHotKey | None = None
        self.hotkey_label = ""
        self.hotkey_pause: GlobalHotKey | None = None
        self.hotkey_pause_label = ""
        self.paused = False
        self._tick_count = 0
        self._dock_state: str | None = None
        self._dock_badge: str | None = None
        self._menu_target = MenuTarget.alloc().init()
        self.console = None
        self.account = prefs.load().get("account", "")
        self._events: list[dict] = []
        self._events_note = "loading"
        self._events_loading = False
        self._toast: str | None = None
        self._select_key: str | None = None
        self._history_cache: tuple[float, list] = (0.0, [])
        self._devices: list[dict] = []
        self._devices_at = 0.0
        self._rec_audio: dict = {}
        self._rec_listen_uid: str | None = None   # 녹음 중 듣는 기기 (볼륨 조절 대상)
        self._console_mode = "inperson"            # 콘솔에 보이는 미팅 형태 (online/inperson)
        self._mode_manual = False                   # 사용자가 직접 고르면 True (자동 판단보다 우선)
        self._archive_ready = False                 # 전사문 보관 폴더를 만들었는지 (문서 폴더 접근 허용 확인)
        self._mode_cache: tuple[float, str, str, str] = (0.0, "inperson", "", "")  # (시각, 형태, 이유, 짧은 근거)
        self._perm_cache: tuple[float, str] = (0.0, "unknown")
        self._perm_requesting = False
        self._volume_cache: tuple[float, float | None] = (0.0, None)
        self._preselect_pending = False
        self._warning: Callable[[], str] | None = None  # 콘솔 상단 경고
        self._stall_notified = False
        self._silent_notified = False
        rumps.events.on_sleep.register(lambda: self._on_sleep())
        rumps.events.on_wake.register(lambda: AppHelper.callAfter(self._on_wake))
        self._asleep = False
        self.prev_output_name: str | None = None
        global _APP
        _APP = self

        self.console_item = rumps.MenuItem(t("콘솔 열기…", "Open console…"), callback=lambda _: self.open_console())
        self.toggle_item = rumps.MenuItem(t("녹음 시작", "Start recording"), callback=self.on_toggle)
        self.pause_item = rumps.MenuItem(t("일시정지", "Pause"), callback=self.on_pause_toggle)
        self.pause_item.hidden = True
        self.status_item = rumps.MenuItem(t("대기 중", "Idle"))
        self.queue_item = rumps.MenuItem(t("처리 대기 없음", "No recordings waiting"))
        self.retry_item = rumps.MenuItem(t("실패한 작업 지금 다시 시도", "Retry failed jobs now"), callback=self.on_retry)
        self.google_item = rumps.MenuItem(t("Google 계정 연결…", "Connect Google account…"), callback=self.on_connect_google)
        self.config_item = rumps.MenuItem(t("설정 파일 열기", "Open config file"), callback=self.on_open_config)
        self.jobs_item = rumps.MenuItem(
            t("작업 폴더 열기", "Open jobs folder"), callback=lambda _: subprocess.run(["open", str(JOBS_DIR)])
        )
        self.log_item = rumps.MenuItem(
            t("로그 보기", "View log"), callback=lambda _: subprocess.run(["open", str(LOG_DIR / "app.log")])
        )
        self.quit_item = rumps.MenuItem(t("종료", "Quit"), callback=self.on_quit)
        self.menu = [
            self.console_item,
            None,
            self.toggle_item,
            self.pause_item,
            self.status_item,
            self.queue_item,
            self.retry_item,
            None,
            self.google_item,
            self.config_item,
            self.jobs_item,
            self.log_item,
            None,
            self.quit_item,
        ]

        n = recover_interrupted()
        if n:
            log.info("중단된 녹음 %d건 복구", n)
        self.worker = Worker(on_change=lambda: AppHelper.callAfter(self.refresh))
        self.model = ModelDownload(self.cfg["whisper"]["model"], on_change=lambda: AppHelper.callAfter(self.refresh))
        self.worker.model_download = self.model
        self.worker.start()

        self.timer = rumps.Timer(self.on_tick, 1)
        self.timer.start()
        AppHelper.callAfter(self._post_launch)

    # ------------------------------------------------------------------ 시작 직후
    def _post_launch(self):
        try:
            self.hotkey = GlobalHotKey(self.cfg.get("hotkey", "ctrl+alt+cmd+r"), lambda: AppHelper.callAfter(self.on_toggle))
            self.hotkey.register()
            self.hotkey_label = self.hotkey.label
        except Exception as e:
            log.exception("단축키 등록 실패")
            notify(i18n.app_name(), t(
                f"단축키를 등록하지 못했습니다: {e}. 메뉴바 아이콘으로 녹음하세요.",
                f"Could not register the shortcut: {e}. Use the menu bar icon to record.",
            ))
        try:
            self.hotkey_pause = GlobalHotKey(
                self.cfg.get("hotkey_pause", "ctrl+alt+cmd+p"),
                lambda: AppHelper.callAfter(self.on_pause_toggle),
            )
            self.hotkey_pause.register()
            self.hotkey_pause_label = self.hotkey_pause.label
        except Exception:
            log.warning("일시정지 단축키 등록 실패", exc_info=True)
        self._install_app_menu()
        if _display_asleep():  # 노트북을 닫은 채(다크 웨이크 중) 앱이 다시 시작된 경우: 앱을 열 때까지 처리하지 않음
            self.worker.pause(t(
                "화면이 꺼진 상태에서 앱이 시작돼 처리를 멈췄어요",
                "Processing paused because the app started while the display was off",
            ))
        self.refresh()
        self._restore_stale_output()
        self._check_mic_permission(prompt=True)
        if self.model.state != "ready":  # 처음 실행: 받아쓰기 모델(약 1.6GB)을 미리 내려받는다
            self.model.start()
        self._register_login_item()
        threading.Thread(target=self._refresh_account, daemon=True).start()

    def _check_mic_permission(self, prompt: bool) -> bool:
        """마이크 권한 확인. 처음이면 권한 요청 창을 띄운다. 거부 상태면 False."""
        try:
            import AVFoundation as AV

            status = AV.AVCaptureDevice.authorizationStatusForMediaType_(AV.AVMediaTypeAudio)
            if status == 0 and prompt:  # 아직 묻지 않음
                AV.AVCaptureDevice.requestAccessForMediaType_completionHandler_(
                    AV.AVMediaTypeAudio, lambda granted: log.info("마이크 권한: %s", granted)
                )
            return status not in (1, 2)  # 1: 제한됨, 2: 거부됨
        except Exception:
            log.exception("마이크 권한 확인 실패")
            return True

    # ------------------------------------------------------------------ 화면 갱신
    def _retitle_menus(self, summary: dict | None = None) -> None:
        self.console_item.title = t("콘솔 열기…", "Open console…")
        self.retry_item.title = t("실패한 작업 지금 다시 시도", "Retry failed jobs now")
        self.config_item.title = t("설정 파일 열기", "Open config file")
        self.jobs_item.title = t("작업 폴더 열기", "Open jobs folder")
        self.log_item.title = t("로그 보기", "View log")
        self.quit_item.title = t("종료", "Quit")
        hk = f"  ({self.hotkey_label})" if self.hotkey_label else ""
        pause_hk = f"  ({self.hotkey_pause_label})" if self.hotkey_pause_label else ""
        s = summary or self.worker.summary()
        if self.recorder:
            self.toggle_item.title = t(f"녹음 종료{hk}", f"Stop recording{hk}")
            self.pause_item.title = t(
                f"{'다시 시작' if self.paused else '일시정지'}{pause_hk}",
                f"{'Resume' if self.paused else 'Pause'}{pause_hk}",
            )
            self.pause_item.hidden = False
            self.pause_item._menuitem.setEnabled_(True)
            title = self.job.title if self.job and self.job.data.get("meeting") else t("일정 확인 중…", "Checking calendar…")
            self.status_item.title = t(f"녹음 중: {title}", f"Recording: {title}")
        else:
            self.toggle_item.title = t(f"녹음 시작{hk}", f"Start recording{hk}")
            self.pause_item.hidden = True
            self.pause_item._menuitem.setEnabled_(False)
            if s["current"]:
                self.status_item.title = t(
                    f"처리 중: {s['current'][0]} ({s['current'][1]})",
                    f"Processing: {s['current'][0]} ({s['current'][1]})",
                )
            else:
                self.status_item.title = t("대기 중", "Idle")
        if s["pending"]:
            fail = t(f", 재시도 대기 {s['failing']}건", f", {s['failing']} waiting to retry") if s["failing"] else ""
            self.queue_item.title = t(f"처리 대기 {s['pending']}건{fail}", f"{s['pending']} waiting{fail}")
        else:
            self.queue_item.title = t("처리 대기 없음", "No recordings waiting")
        self.google_item.title = (
            t("Google 계정 다시 연결…", "Reconnect Google account…") if TOKEN_PATH.exists()
            else t("Google 계정 연결…", "Connect Google account…")
        )

    def refresh(self):
        s = self.worker.summary()
        self._retitle_menus(s)
        if not self.recorder:
            if s["current"]:
                self.title = ICON_BUSY
            elif s["failing"]:
                self.title = f"{ICON_WARN}{s['failing']}"
            else:
                self.title = ICON_IDLE
        self._update_dock(s)
        if self.console is not None and self.console.is_visible():
            self.push_console()

    def on_tick(self, _):
        self._test_control_tick()
        if self._asleep:  # 노트북을 닫은 동안(다크 웨이크 포함)은 주기 작업을 하지 않는다
            return
        self._tick_count += 1
        if self.recorder:
            self.title = f"{'⏸' if self.paused else ICON_REC} {_fmt_elapsed(self.recorder.elapsed)}"
            self._update_dock()
            if self._tick_count % 2 == 0:
                self._watch_recording()
        else:
            if self._tick_count % 15 == 0:
                self.refresh()
            if self._tick_count % 5 == 0:
                self._keep_sound_normal()
        if self.console is not None and self.console.is_visible():
            if self._tick_count % 120 == 0:
                self._refresh_events()
            self.push_console()

    def _test_control_tick(self) -> None:
        """UI 없이 콘솔 동작을 확인하는 배포 테스트용 제어 파일."""
        control = os.environ.get("MEETREC_TEST_CONTROL")
        if not control:
            return
        path = Path(control)
        try:
            if path.exists():
                msg = json.loads(path.read_text(encoding="utf-8"))
                path.unlink()
                self._handle_console(msg)
            state = self.console_state()
            state["_menu_titles"] = [item.title for item in self.menu.values() if hasattr(item, "title")]
            Path(f"{path}.state.json").write_text(
                json.dumps(state, ensure_ascii=False), encoding="utf-8"
            )
        except Exception:
            log.exception("테스트 제어 파일 처리 실패: %s", path)

    # ------------------------------------------------------------------ 녹음 중 감시 / 평소 소리 설정
    def _detect_call_during_recording(self) -> None:
        """녹음을 먼저 시작하고 화상회의에 들어간 경우: 화상회의 앱이 마이크를 쓰면 이 녹음을 비대면으로 바꾼다.
        마이크는 녹음 도중에 바꾸지 않는다 (끊김 없이 계속 녹음)."""
        job = self.job
        if job is None or not audiodev.available():
            return
        info = job.data.get("recording") or {}
        if info.get("mode") == "online":
            return
        try:
            users = audiodev.mic_users()
        except audiodev.AudioDevError:
            return
        own = {os.getpid()}
        proc = getattr(self.recorder, "_proc", None)
        if proc is not None:
            own.add(proc.pid)
        apps = callmode.call_apps(users, own)
        if apps:
            info["mode"] = "online"
            info["mode_detected"] = ", ".join(apps)
            job.save()
            log.info("녹음 중 화상회의 감지 → 비대면으로 바꿈: %s", info["mode_detected"])
            self.push_console()

    def _watch_recording(self) -> None:
        """녹음 중 2초마다: 오디오가 끊겼으면 다시 연결, 소리 출력이 바뀌었으면 녹음 경로로 다시 연결."""
        rec = self.recorder
        if rec is None or self.paused:
            return
        if self._tick_count % 10 == 0:
            self._detect_call_during_recording()
        if rec.stalled_for > 4:
            if rec.restart_stream():
                self._warning = None
                if getattr(rec, "restarts_without_audio", 0) >= 3:
                    # 다시 연결해도 소리가 전혀 안 들어옴: '계속됩니다'가 아니라 녹음이 안 되고 있다고 알린다
                    self._warning = lambda: t(
                        "녹음에 소리가 들어오지 않고 있어요. 녹음을 종료하고 다시 시작해 주세요.",
                        "No audio is reaching the recording. Stop and start the recording again.",
                    )
                    if not self._silent_notified:
                        log.warning("녹음 도우미를 %d번 다시 시작해도 소리가 들어오지 않음", rec.restarts_without_audio)
                        notify(i18n.app_name(), t(
                            "녹음에 소리가 들어오지 않고 있어요. 녹음을 종료하고 다시 시작해 주세요.",
                            "No audio is reaching the recording. Stop and start the recording again.",
                        ))
                        self._silent_notified = True
                elif not self._stall_notified and getattr(rec, "got_audio", True):
                    notify(i18n.app_name(), t(
                        "녹음이 잠깐 끊겨 다시 연결했어요. 녹음은 계속됩니다.",
                        "Recording briefly disconnected and reconnected. Recording continues.",
                    ))
                    self._stall_notified = True
            else:
                self._warning = lambda: t(
                    "녹음 기기 연결이 끊겼어요. 녹음을 종료하고 다시 시작해 주세요.",
                    "The recording device disconnected. Stop and start the recording again.",
                )
        if getattr(rec, "kind", "") == "tap":
            return  # BlackHole 없는 녹음은 출력 기기와 상관없음
        oc = self.cfg.get("output_switch") or {}
        target = oc.get("recording_output", "")
        if not (oc.get("enabled") and self.cfg.get("auto_devices", True) and audiodev.available()):
            return
        try:
            cur = audiodev.current_output()
        except audiodev.AudioDevError:
            return
        if cur.get("name") == target:
            return
        # 소리 메뉴 등에서 출력을 바꾼 경우: 그 기기로 들으면서 계속 녹음되도록 다시 묶는다.
        new_main = cur.get("main_uid") if cur.get("aggregate") else cur.get("uid")
        if not new_main or "BlackHole" in (cur.get("name") or ""):
            new_main = self._rec_listen_uid or ""
        try:
            info = audiodev.prepare_output(target, main=new_main, activate=True)
        except audiodev.AudioDevError as e:
            error = str(e)
            self._warning = lambda: t(
                f"소리 출력이 바뀌어 상대방 소리가 녹음되지 않고 있어요 ({error})",
                f"The audio output changed, so the other side is not being recorded ({error})",
            )
            return
        self._rec_listen_uid = info.get("main_uid")
        self._rec_audio["output"] = info.get("main_name")
        shown_name = devices.display_name(info.get("main_name") or "")
        log.info("녹음 중 출력 변경 감지 → %s + BlackHole로 다시 연결", info.get("main_name"))
        notify(i18n.app_name(), t(
            f"소리 출력을 {info.get('main_name')}(으)로 바꿨어요. 녹음은 계속됩니다. 볼륨은 콘솔에서 조절하세요.",
            f"Audio output changed to {shown_name}. Recording continues. Adjust volume in the console.",
        ))
        self.push_console()

    def _keep_sound_normal(self) -> None:
        """녹음하지 않을 때는 맥의 소리 설정을 평소대로: 녹음용 기기가 기본 출력·입력으로 남아 있으면 되돌린다."""
        if not audiodev.available() or self.recorder:
            return
        oc = self.cfg.get("output_switch") or {}
        try:
            cur = audiodev.current_output()
            if cur.get("name") == oc.get("recording_output") or cur.get("uid") == audiodev.OUTPUT_UID:
                back = cur.get("main_uid") or "BuiltInSpeakerDevice"
                audiodev.set_output(back)
                log.info("녹음 중이 아닌데 출력이 녹음용 기기여서 되돌림: %s", cur.get("main_name") or back)
                self._remove_recording_devices()
            cin = audiodev.current_input()
            if cin.get("uid") == audiodev.INPUT_UID or cin.get("name") == self.cfg.get("input_device"):
                audiodev.set_input("BuiltInMicrophoneDevice")
                log.info("녹음 중이 아닌데 기본 입력이 녹음용 기기여서 맥북 마이크로 되돌림")
                self._remove_recording_devices()
        except audiodev.AudioDevError as e:
            log.debug("소리 설정 확인 실패: %s", e)

    def _remove_recording_devices(self) -> None:
        """녹음이 끝나면 녹음용 기기를 지워 소리 메뉴에 남지 않게 한다 (다음 녹음 때 다시 만든다)."""
        if not (self.cfg.get("auto_devices", True) and audiodev.available()):
            return
        oc = self.cfg.get("output_switch") or {}
        for name, uid in ((oc.get("recording_output", ""), audiodev.OUTPUT_UID), (self.cfg["input_device"], audiodev.INPUT_UID)):
            try:
                audiodev.remove(name, uid)
            except audiodev.AudioDevError as e:
                log.warning("녹음용 기기 정리 실패(%s): %s", name, e)

    def _on_sleep(self) -> None:
        """노트북을 닫아 잠자기에 들어가면: 녹음을 끝내고, 압축·전사·발송을 멈춘다.

        잠자기 중에도 macOS가 잠깐씩 깨는 순간(다크 웨이크)에 작업이 이어지면 배터리가 닳으므로,
        멈춘 작업은 사용자가 앱을 다시 열 때(콘솔·Dock 클릭·앱 실행) 이어서 한다.
        """
        self._asleep = True
        self.worker.pause(t("노트북을 닫아 처리를 멈췄어요", "Processing paused because the laptop was closed"))
        if self.recorder:
            log.info("노트북 잠자기 → 녹음 종료로 처리")
            try:
                self.stop_recording(reason=t(
                    "노트북을 닫아 녹음을 종료했어요", "Recording stopped because the laptop was closed"
                ))
            except Exception:
                log.exception("잠자기 중 녹음 종료 실패")

    def _on_wake(self) -> None:
        self._asleep = False
        # 화면이 실제로 켜졌을 때만(다크 웨이크 제외) 기다리는 작업을 알려 준다.
        AppHelper.callLater(5, self._remind_paused_jobs)
        self.refresh()

    def _remind_paused_jobs(self) -> None:
        if self._asleep or not self.worker.paused:
            return
        if _display_asleep():
            return
        n = self.worker.summary()["pending"]
        if n:
            notify(i18n.app_name(), t(
                f"처리를 기다리는 녹음이 {n}건 있어요. Dock의 🎙를 눌러 앱을 열면 이어서 처리합니다.",
                f"{n} recordings are waiting. Click 🎙 in the Dock to open the app and resume processing.",
            ))

    def resume_processing(self, why: str = "") -> None:
        """멈춰 둔 처리와 자동 재시도를 멈춘 작업을 다시 시작한다 (앱을 열었을 때)."""
        if self._asleep:
            return
        s = self.worker.summary()
        if self.worker.paused or s["gave_up"]:
            log.info("이어서 처리: %s", why or "사용자 요청")
            self.worker.retry_all_now()
            self.refresh()

    def _listen_volume(self) -> dict | None:
        """녹음 중 듣는 기기 볼륨 (다중 출력 기기라 키보드 볼륨 키 대신 콘솔에서 조절)."""
        if not self._rec_listen_uid:
            return None
        now = time.monotonic()
        if now - self._volume_cache[0] > 1.0:
            try:
                v = audiodev.volume(self._rec_listen_uid)
            except audiodev.AudioDevError:
                v = None
            self._volume_cache = (now, v)
        v = self._volume_cache[1]
        return {"device": devices.display_name(self._rec_audio.get("output") or ""), "value": v} if v is not None else None

    def set_listen_volume(self, value: float) -> None:
        if self._rec_listen_uid:
            try:
                audiodev.volume(self._rec_listen_uid, value)
            except audiodev.AudioDevError as e:
                self._toast = str(e)

    def _register_login_item(self) -> None:
        """DMG로 설치한 앱: 처음 한 번 '로그인 시 열기'에 등록 (터미널 설치는 LaunchAgent가 이미 함).

        사용자가 시스템 설정 → 일반 → 로그인 항목에서 끄면 그대로 둔다 (다시 켜지 않음).
        """
        if not transcribe._bundled_python():
            return
        data = prefs.load()
        if data.get("login_item_done"):
            return
        try:
            from ServiceManagement import SMAppService

            ok, err = SMAppService.mainAppService().registerAndReturnError_(None)
            log.info("로그인 항목 등록: %s %s", ok, err or "")
        except Exception as e:
            log.warning("로그인 항목 등록 실패: %s", e)
        data["login_item_done"] = True
        prefs.save(data)

    def _calendar_source(self) -> str:
        """일정을 어디서 가져올지: google(연결한 Google 계정) → mac(맥 캘린더 앱) → none."""
        want = str((self.cfg.get("calendar") or {}).get("source", "auto")).lower()
        if want in ("auto", "google") and output.google_connected():
            return "google"
        if want in ("auto", "mac") and maccal.status() == "authorized":
            return "mac"
        return "none"

    def _capture_permission(self, fresh: bool = False) -> str:
        """BlackHole 없는 녹음에 필요한 '시스템 오디오 녹음' 권한 (granted/denied/unknown). 30초 캐시."""
        now = time.monotonic()
        if fresh or now - self._perm_cache[0] > 30:
            try:
                st = audiodev._run("capture-permission").get("status", "unknown")
            except audiodev.AudioDevError:
                st = "unknown"
            self._perm_cache = (now, st)
        return self._perm_cache[1]

    def _request_capture_permission(self) -> None:
        """처음 한 번 macOS의 '시스템 오디오 녹음' 허용 창을 띄운다 (다른 스레드에서)."""
        if self._perm_requesting:
            return
        self._perm_requesting = True

        def work():
            try:
                st = audiodev._run("capture-permission", "--request", timeout=130).get("status", "unknown")
                log.info("시스템 오디오 녹음 권한: %s", st)
            except audiodev.AudioDevError as e:
                log.warning("시스템 오디오 녹음 권한 요청 실패: %s", e)
            finally:
                self._perm_requesting = False
                self._perm_cache = (0.0, "unknown")
                AppHelper.callAfter(self.push_console)

        threading.Thread(target=work, daemon=True).start()

    def _capture_mode(self, cfg: dict | None = None) -> str:
        """녹음 방식: tap(BlackHole 없이, macOS 14.2+) 또는 blackhole(예전 방식)."""
        want = str((cfg or self.cfg).get("capture", "auto")).lower()
        if want == "blackhole":
            return "blackhole"
        return "tap" if tap_supported() else "blackhole"

    def _detect_mode(self, fresh: bool = False) -> tuple[str, str]:
        """지금 화상회의 앱(Google Meet·Teams 등)이 마이크를 쓰면 비대면, 아니면 대면. 3초 캐시."""
        now = time.monotonic()
        if fresh or now - self._mode_cache[0] > 3.0:
            users = None
            if audiodev.available() and not self.recorder:  # 녹음 중엔 우리 앱도 마이크를 써서 판단하지 않음
                try:
                    users = audiodev.mic_users()
                except audiodev.AudioDevError as e:
                    log.debug("마이크 사용 앱 확인 실패: %s", e)
            mode, reason = callmode.detect(users, {os.getpid()})
            self._mode_cache = (now, mode, reason, callmode.short_reason(users, {os.getpid()}))
        return self._mode_cache[1], self._mode_cache[2]

    # ------------------------------------------------------------------ Dock
    def _update_dock(self, summary: dict | None = None) -> None:
        """녹음 중이면 빨간 아이콘 + 경과 시간, 처리 중이면 '…', 실패가 있으면 '!' 배지."""
        try:
            nsapp = NSApplication.sharedApplication()
            state = "recording" if self.recorder else "idle"
            if state != self._dock_state:
                nsapp.setApplicationIconImage_(appicon.image(512, state))
                self._dock_state = state
            if self.recorder:
                badge = "⏸" if self.paused else _fmt_elapsed(self.recorder.elapsed)
            else:
                s = summary or self.worker.summary()
                badge = "…" if s["current"] else ("⏸" if s["paused"] and s["pending"] else ("!" if s["failing"] else ""))
            if badge != self._dock_badge:
                nsapp.dockTile().setBadgeLabel_(badge or None)
                self._dock_badge = badge
        except Exception:
            log.debug("Dock 갱신 실패", exc_info=True)

    def on_dock_click(self):
        """Dock 아이콘 클릭: 콘솔 창을 연다."""
        self.open_console()

    def _menu_item(self, title: str, key: str | None = None, callback=None, shortcut: str = "") -> NSMenuItem:
        item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, "runAction:" if callback else None, shortcut)
        if callback:
            item.setTarget_(self._menu_target)
            item.setRepresentedObject_(key)
            _ACTIONS[key] = callback
        item.setEnabled_(callback is not None)
        return item

    def dock_menu(self) -> NSMenu:
        """Dock 아이콘 우클릭 메뉴 (메뉴바 메뉴와 같은 내용)."""
        self.refresh()
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)
        menu.addItem_(self._menu_item(t("콘솔 열기", "Open console"), "d_console", self.open_console))
        menu.addItem_(NSMenuItem.separatorItem())
        if self.recorder:
            elapsed = _fmt_elapsed(self.recorder.elapsed)
            menu.addItem_(self._menu_item(t(f"녹음 종료 ({elapsed})", f"Stop recording ({elapsed})"), "d_toggle", self.on_toggle))
            menu.addItem_(self._menu_item(
                t("다시 시작" if self.paused else "일시정지", "Resume" if self.paused else "Pause"),
                "d_pause", self.on_pause_toggle,
            ))
        else:
            menu.addItem_(self._menu_item(t("녹음 시작", "Start recording"), "d_toggle", self.on_toggle))
        menu.addItem_(self._menu_item(self.status_item.title))
        menu.addItem_(self._menu_item(self.queue_item.title))
        menu.addItem_(NSMenuItem.separatorItem())
        if self.worker.summary()["failing"]:
            menu.addItem_(self._menu_item(
                t("실패한 작업 지금 다시 시도", "Retry failed jobs now"),
                "d_retry", lambda: self.on_retry(None),
            ))
        menu.addItem_(self._menu_item(self.google_item.title, "d_google", lambda: self.on_connect_google(None)))
        menu.addItem_(self._menu_item(t("설정 파일 열기", "Open config file"), "d_config", lambda: self.on_open_config(None)))
        menu.addItem_(self._menu_item(
            t("작업 폴더 열기", "Open jobs folder"), "d_jobs", lambda: subprocess.run(["open", str(JOBS_DIR)])
        ))
        menu.addItem_(self._menu_item(
            t("로그 보기", "View log"), "d_log", lambda: subprocess.run(["open", str(LOG_DIR / "app.log")])
        ))
        return menu

    def _install_app_menu(self) -> None:
        """앱이 앞에 있을 때 화면 맨 위에 보이는 메뉴 (⌘Q 종료 등)."""
        try:
            main = NSMenu.alloc().init()
            app_item = NSMenuItem.alloc().init()
            main.addItem_(app_item)
            sub = NSMenu.alloc().initWithTitle_(i18n.app_name())
            sub.setAutoenablesItems_(False)
            sub.addItem_(self._menu_item(t("콘솔 열기", "Open console"), "m_console", self.open_console, "0"))
            sub.addItem_(self._menu_item(t("녹음 시작/종료", "Start/stop recording"), "m_toggle", self.on_toggle))
            if self.recorder:
                sub.addItem_(self._menu_item(
                    t("다시 시작" if self.paused else "일시정지", "Resume" if self.paused else "Pause"),
                    "m_pause", self.on_pause_toggle,
                ))
            sub.addItem_(self._menu_item(
                t("설정 파일 열기…", "Open config file…"), "m_config", lambda: self.on_open_config(None), ","
            ))
            sub.addItem_(NSMenuItem.separatorItem())
            sub.addItem_(self._menu_item(
                t("미팅 녹취 종료", "Quit Meeting Recorder"), "m_quit", lambda: self.on_quit(None), "q"
            ))
            app_item.setSubmenu_(sub)
            NSApplication.sharedApplication().setMainMenu_(main)
        except Exception:
            log.warning("앱 메뉴 설정 실패", exc_info=True)

    def prepare_quit(self) -> None:
        if self.recorder:
            self.stop_recording()
        self._restore_output()

    # ------------------------------------------------------------------ 콘솔
    def open_console(self) -> None:
        if self.console is None:
            try:
                from meetrec.console import ConsoleWindow

                self.console = ConsoleWindow(self.on_console_message)
            except Exception as e:
                log.exception("콘솔을 열지 못함")
                dialogs.info(t("콘솔을 열 수 없습니다", "Cannot open console"), str(e))
                return
        self.console.show()
        log.info("콘솔 열기")
        self.resume_processing(t("콘솔을 열었어요", "The console was opened"))
        if self._capture_mode() == "tap" and self._capture_permission(fresh=True) == "unknown":
            self._request_capture_permission()
        self._ensure_archive_dir()
        self._preselect_pending = True  # 일정 목록을 받으면 지금 진행 중인 일정을 녹음 대기로 고른다
        self._mode_manual = False       # 미팅 형태는 다시 자동 판단 (화상회의 켜짐 → 비대면, 아니면 대면)
        self._preselect_current_event()
        self._refresh_events()
        self.push_console(force=True)

    def _ensure_archive_dir(self) -> None:
        """전사문 보관 폴더를 미리 만든다. 처음이면 macOS가 '문서' 폴더 접근을 묻는데,
        미팅이 끝난 뒤(사용자가 자리에 없을 때)가 아니라 콘솔을 연 지금 묻도록. 묻는 동안 화면이 멈추지 않게 따로 실행."""
        if not output.archive_enabled(self.cfg) or self._archive_ready:
            return

        def work():
            try:
                output.archive_dir(self.cfg).mkdir(parents=True, exist_ok=True)
                self._archive_ready = True
            except OSError as e:
                log.warning("전사문 보관 폴더를 만들지 못함: %s", e)

        threading.Thread(target=work, daemon=True).start()

    def _current_event(self) -> dict | None:
        """지금 진행 중이거나 10분 안에 시작하는 일정 (여럿이면 가장 최근에 시작한 것)."""
        now = datetime.now().astimezone()
        soon = now + timedelta(minutes=int(self.cfg["calendar"].get("lookahead_minutes", 10)))
        best = None
        for m in self._events:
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

    def push_console(self, force: bool = False) -> None:
        if self.console is None:
            return
        try:
            self.console.push(self.console_state(), force=force)
        except Exception:
            log.exception("콘솔 갱신 실패")

    def _refresh_account(self) -> None:
        """연결된 Google 계정 주소를 확인해 둔다 (받는 사람 기본값)."""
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
        AppHelper.callAfter(self.push_console)

    def _default_recipients(self) -> list[str]:
        my = (self.cfg.get("my_email") or "").strip().lower()
        _, selected = prefs.recipients(my or self.account)
        return selected

    def _refresh_events(self) -> None:
        """콘솔에 보여 줄 오늘 일정 (지금부터 오늘 밤까지, 진행 중인 것 포함)."""
        if self._events_loading:
            return
        src = self._calendar_source()
        if src == "none":
            self._events = []
            self._events_note = ""
            return
        self._events_loading = True

        def work():
            try:
                cfg = load_config()
                now = datetime.now().astimezone()
                end = now.replace(hour=23, minute=59, second=59)
                if (end - now).total_seconds() < 3 * 3600:
                    end = now + timedelta(hours=3)
                if src == "google":
                    events = list_events(get_credentials(interactive=False), cfg, now - timedelta(hours=1), end)
                else:
                    events = maccal.list_events(now - timedelta(hours=1), end)
                events = [m for m in events if datetime.fromisoformat(m["end"].replace("Z", "+00:00")) > now]
                learned = labels.load_learned(LEARNED_LABELS_PATH)
                for m in events:
                    m["_labels"] = (
                        labels.full_label_names(labels.classify(m, cfg, self.account, dict(learned)), cfg)[1:]
                        if labels.per_client(cfg) else []
                    )
                self._events, self._events_note = events, ""
                AppHelper.callAfter(self._preselect_current_event)
            except AuthRequired:
                self._events_note = "reconnect"
            except Exception as e:
                log.warning("일정 목록 조회 실패: %s", e)
                self._events_note = "failed"
            finally:
                self._events_loading = False
            AppHelper.callAfter(self.push_console)

        threading.Thread(target=work, daemon=True).start()

    def _events_note_text(self) -> str:
        if self._events_note == "loading":
            return t("불러오는 중…", "Loading…")
        if self._events_note == "reconnect":
            return t("Google 계정을 다시 연결해 주세요", "Reconnect your Google account")
        if self._events_note == "failed":
            return t("일정을 불러오지 못했어요", "Could not load events")
        return ""

    def _console_meeting(self, key: str) -> dict | None:
        if key.startswith("cal:"):
            eid = key[4:]
            m = next((e for e in self._events if e.get("event_id") == eid), None)
            return {k: v for k, v in m.items() if not k.startswith("_")} if m else None
        if key.startswith("con:"):
            mid = key[4:]
            m = next((x for x in prefs.meetings() if x.get("id") == mid), None)
            return console_meeting(m["title"], m.get("attendees") or [], mid) if m else None
        return None

    def _preview_labels(self, meeting: dict) -> list[str]:
        """하위 라벨(미팅녹취/고객사명) 미리보기. 기본 설정(라벨 하나만)에서는 빈 목록."""
        cfg = self.cfg
        if not labels.per_client(cfg):
            return []
        learned = labels.load_learned(LEARNED_LABELS_PATH)
        return labels.full_label_names(labels.classify(meeting, cfg, self.account, dict(learned)), cfg)[1:]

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
            if job is self.job or (self.job and job.id == self.job.id):
                status, tone = t("녹음 중", "Recording"), "rec"
            elif st == "recording":
                status, tone = t("녹음 중", "Recording"), "rec"
            elif st == "awaiting_meeting":
                status, tone = t("미팅명 입력 대기", "Waiting for meeting name"), "warn"
            elif st in PROCESSABLE and job.id == current_id:
                status, tone = jobs.step_label(st), "busy"
            elif st in PROCESSABLE and d.get("gave_up"):
                status, tone = t("자동 재시도 멈춤", "Automatic retries stopped"), "error"
                error = str(d.get("last_error") or "")[:200]
            elif st in PROCESSABLE and self.worker.paused:
                status, tone = t("대기 (노트북 닫힘)", "Waiting (laptop closed)"), "muted"
            elif st in PROCESSABLE and d.get("last_error"):
                n = d.get("auto_retries", d.get("attempts", 0))
                status, tone = t(f"재시도 대기 ({n}회째)", f"Waiting to retry (attempt {n})"), "error"
                error = str(d.get("last_error"))[:200]
            else:
                status, tone = t("처리 대기", "Waiting"), "muted"
            labels_ = [n.split("/", 1)[1] for n in (d.get("label_names") or []) if "/" in n]
            if not labels_ and meeting:
                labels_ = self._preview_labels(meeting)
            elapsed = self.recorder.elapsed if (self.job and job.id == self.job.id and self.recorder) else rec.get("duration_sec")
            rows.append({
                "when": when(rec.get("started_at") or d.get("created_at")),
                "title": meeting.get("title") or t("(미팅 확인 중)", "(Checking meeting)"),
                "duration": dur(elapsed),
                "labels": labels_,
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
                folder = ""  # 사용자가 옮기거나 지운 경우
            count = t(f" ({len(mids)}통)", f" ({len(mids)} messages)") if len(mids) > 1 else ""
            status = t(f"발송 완료{count}", f"Sent{count}") if mids else t("저장 완료", "Saved")
            rows.append({
                "when": when(h.get("sent_at")),
                "title": h.get("title") or "",
                "duration": dur(h.get("duration_sec")),
                "labels": [n.split("/", 1)[1] for n in (h.get("labels") or []) if "/" in n],
                "recipients": h.get("recipients") or ([] if mids else [t("내 맥 폴더", "My Mac folder")]),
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
            source_label = {
                "calendar": t("캘린더 일정", "Calendar event"),
                "console": t("콘솔에서 만든 미팅", "Console meeting"),
                "manual": t("직접 입력", "Entered manually"),
            }
            recording = {
                "title": meeting["title"] if meeting else t("일정 확인 중…", "Checking calendar…"),
                "resolved": bool(meeting),
                "source_label": source_label.get((meeting or {}).get("source"), t("확인 중", "Checking")),
                "labels": self._preview_labels(meeting) if meeting else [],
                "attendees_text": ", ".join(a["email"] for a in (meeting or {}).get("attendees", [])[:8]),
                "elapsed": self.recorder.elapsed,
                "started": datetime.fromisoformat(self.job.data["recording"]["started_at"]).strftime("%H:%M"),
                "paused": self.paused,
            }
            rinfo = self.job.data.get("recording") or {}
            lv_sys, lv_mic = self.recorder.levels() if hasattr(self.recorder, "levels") else (0.0, 0.0)
            team_email, team_on = prefs.team()
            choice = self.job.data.get("send_team")
            recording["team"] = {
                "email": team_email,
                "external": labels.is_external(meeting, self.cfg, self.account or my),
                "on": team_on if choice is None else bool(choice),
            }
            recording.update(
                mode=rinfo.get("mode") or "inperson",
                mode_detected=rinfo.get("mode_detected") or "",
                mic=devices.display_name((self._rec_audio or {}).get("input") or rinfo.get("mic") or ""),
                levels={"sys": _meter(lv_sys), "mic": _meter(lv_mic)},
            )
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
            try:
                created = datetime.fromisoformat(m["created_at"]).strftime("%m/%d")
            except Exception:
                created = ""
            console_meetings.append({
                "key": f"con:{m['id']}", "id": m["id"], "title": m["title"], "attendees": m.get("attendees") or [],
                "labels": self._preview_labels(cm), "created": created,
            })
        mode_reason = ""
        if self.recorder and self.job:
            mode = self.job.data["recording"].get("mode", self._console_mode)
        elif self._mode_manual:
            mode = self._console_mode
        else:
            mode, mode_reason = self._detect_mode()
            self._console_mode = mode
        audio = self._resolve_audio(mode=mode)
        live_state = self.live.state() if self.live else {"state": "off", "engine": ""}
        state = {
            "lang": i18n.lang(),
            "app_name": i18n.app_name(),
            "mode": mode,
            "mode_auto": not self._mode_manual and not self.recorder,
            "mode_reason": mode_reason,
            "mode_hint": self._mode_cache[3] if not self._mode_manual and not self.recorder else "",
            "warning": self._warning() if self._warning else None,
            "volume": self._listen_volume() if self.recorder else None,
            "audio": {
                "inputs": [{"uid": d["uid"], "name": devices.display_name(d["name"]), "builtin": devices.is_builtin(d)} for d in audio["inputs"]],
                "outputs": [{"uid": d["uid"], "name": devices.display_name(d["name"]), "builtin": devices.is_builtin(d)} for d in audio["outputs"]],
                "input": (audio["input"] or {}).get("uid", ""),
                "output": (audio["output"] or {}).get("uid", ""),
                "notes": audio["notes"],
                "in_use": ({key: devices.display_name(value or "") for key, value in self._rec_audio.items()}
                           if self.recorder else None),
            },
            "hotkey": self.hotkey_label,
            "hotkey_pause": self.hotkey_pause_label,
            "can_record": True,
            "recording": recording,
            "processing": f"{s['current'][0]} · {s['current'][1]}" if s["current"] else (
                t(
                    f"{s['paused']} · 처리 대기 {s['pending']}건",
                    f"{s['paused']} · {s['pending']} waiting",
                ) if s["paused"] and s["pending"] else ""),
            "meetings": {"events": events, "events_note": self._events_note_text(), "console": console_meetings},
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
            "calendar": {"source": self._calendar_source(), "mac_status": maccal.status()},
            "capture": self._capture_mode(),
            "model": {"state": self.model.state, "percent": self.model.percent if self.model.state == "downloading" else 100,
                      "error": self.model.error},
            "capture_permission": self._capture_permission() if self._capture_mode() == "tap" else "granted",
            "live": {
                "enabled": prefs.live_enabled(),
                "engine": prefs.live_engine(),
                "engine_in_use": str(live_state.get("engine") or ""),
                "claude_available": _claude_available(),
                **{key: value for key, value in live_state.items() if key != "engine"},
            },
        }
        if self._toast:
            state["toast"], self._toast = self._toast, None
        if self._select_key:
            state["select_key"], self._select_key = self._select_key, None
        return state

    def on_console_message(self, msg: dict) -> None:
        AppHelper.callAfter(self._handle_console, msg)

    def _handle_console(self, msg: dict) -> None:
        action = msg.get("action")
        if action == "js_error":
            log.warning("콘솔 화면 오류: %s (줄 %s)", msg.get("message"), msg.get("line"))
            return
        log.info("콘솔: %s", action)
        if action == "ready":
            pass
        elif action == "set_language":
            i18n.set_lang(str(msg.get("lang") or ""))
            self._retitle_menus()
            self._install_app_menu()
            if self.console is not None:
                self.console.set_title(i18n.app_name())
            self.push_console(force=True)
        elif action == "start":
            if not self.recorder:
                key = str(msg.get("key") or "auto")
                meeting = None if key == "auto" else self._console_meeting(key)
                if key != "auto" and meeting is None:
                    self._toast = t(
                        "고른 미팅을 찾지 못했어요. 다시 골라 주세요.",
                        "Could not find that meeting. Select it again.",
                    )
                else:
                    mode = str(msg.get("mode") or self._console_mode)
                    self.start_recording(meeting=meeting, mode=mode if mode in prefs.MODES else None)
        elif action == "stop":
            if self.recorder:
                self.stop_recording()
        elif action == "pause":
            self.pause_recording()
        elif action == "resume":
            self.resume_recording()
        elif action == "create_meeting":
            title = str(msg.get("title") or "").strip()
            if title:
                attendees = prefs.parse_emails(str(msg.get("attendees") or ""))
                m = prefs.add_meeting(title, attendees)
                self._select_key = f"con:{m['id']}"
                self._toast = t(f"'{title}' 미팅을 만들었어요", f"Created meeting '{title}'")
        elif action == "set_audio":
            kind, uid = str(msg.get("kind") or ""), str(msg.get("uid") or "")
            dev = next((d for d in self._audio_devices() if d["uid"] == uid), None)
            if dev and kind in ("input", "output"):
                prefs.set_audio_choice(kind, uid, dev["name"], self._console_mode)
                if self.recorder:
                    self._toast = t(
                        "녹음 중에는 바뀌지 않아요. 다음 녹음부터 이 기기를 써요.",
                        "This cannot change while recording. The next recording will use this device.",
                    )
        elif action == "set_mode":
            mode = str(msg.get("mode") or "")
            if mode in prefs.MODES and not self.recorder:
                self._console_mode = mode
                self._mode_manual = True  # 직접 고름: 이번 콘솔에서는 자동 판단보다 우선
                prefs.set_last_mode(mode)
        elif action == "auto_mode":
            self._mode_manual = False
        elif action == "set_volume":
            try:
                self.set_listen_volume(float(msg.get("value")))
                self._volume_cache = (0.0, None)
            except (TypeError, ValueError):
                pass
        elif action == "refresh_audio":
            self._audio_devices(max_age=0)
        elif action == "delete_meeting":
            prefs.delete_meeting(str(msg.get("id") or ""))
        elif action in ("toggle_recipient", "add_recipient"):
            email = str(msg.get("email") or "").strip().lower()
            if action == "add_recipient" and email.startswith("#"):  # '#채널 a@x, b@y' → 그룹 저장
                g = prefs.add_group_text(email)
                self._toast = t(
                    f"{g['name']} 그룹 저장 ({len(g['emails'])}명)",
                    f"Saved {g['name']} group ({len(g['emails'])} people)",
                ) if g else t(
                    "'#채널이름' 뒤에 메일 주소들을 붙여 넣어 주세요",
                    "Paste email addresses after '#channel-name'",
                )
            elif not prefs.is_recipient(email):
                self._toast = t("메일 주소 형식이 아니에요", "That is not a valid email address")
            else:
                prefs.add_recipient(email)
                on = bool(msg.get("on", True)) if action == "toggle_recipient" else True
                if self.recorder and self.job:
                    cur = list(self.job.data.get("recipients") or self._default_recipients())
                else:
                    cur = self._default_recipients()
                cur = [e for e in cur if e != email] + ([email] if on else [])
                if not cur:
                    self._toast = t("받는 메일은 하나 이상 골라야 해요", "Select at least one recipient")
                elif self.recorder and self.job:
                    self.job.data["recipients"] = cur
                    self.job.save()
                else:
                    prefs.set_default_recipients(cur)
        elif action == "set_team_email":
            email = str(msg.get("email") or "").strip().lower()
            if prefs.set_team_email(email):
                self._toast = (
                    t(f"외부 미팅 전사문을 {email}에도 보내요", f"External meeting transcripts will also go to {email}")
                    if email else t("팀 계정 발송을 껐어요", "Disabled delivery to the team account")
                )
            else:
                self._toast = t("메일 주소 형식이 아니에요", "That is not a valid email address")
        elif action == "set_team_enabled":
            prefs.set_team_enabled(bool(msg.get("on")))
        elif action == "set_live":
            on = bool(msg.get("on"))
            prefs.set_live_enabled(on)
            if on and self.recorder and self.job and self.live is None:
                self._start_live_session()
            elif not on:
                self._stop_live_session()
        elif action == "set_live_engine":
            prefs.set_live_engine(str(msg.get("value") or ""))
        elif action == "set_share":
            if self.live:
                self.live.set_share(bool(msg.get("on")))
        elif action == "open_live":
            if self.live:
                url = str(self.live.state().get("url") or "")
                if url:
                    subprocess.run(["open", url])
        elif action == "copy_share":
            if self.live:
                url = str((self.live.state().get("share") or {}).get("url") or "")
                if url:
                    board = NSPasteboard.generalPasteboard()
                    board.clearContents()
                    board.setString_forType_(url, NSPasteboardTypeString)
                    self._toast = t("주소를 복사했어요", "Copied address")
        elif action == "set_team_for_recording":  # 이번 미팅만 팀 계정에 보내거나 빼기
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
            self.on_retry(None)
        elif action == "connect_calendar":
            if maccal.status() in ("denied", "restricted", "write_only"):
                subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Calendars"])
                self._toast = t(
                    "시스템 설정에서 '미팅 녹취'의 캘린더 접근을 '전체 접근'으로 켜 주세요.",
                    "In System Settings → Privacy & Security → Calendars, give Meeting Recorder full access.",
                )
            else:
                maccal.request_access(lambda ok: AppHelper.callAfter(self._refresh_events))
        elif action == "open_path":
            path = str(msg.get("path") or "")
            if output.is_inside_output(path, self.cfg) and Path(path).exists():
                subprocess.run(["open", path])
        elif action == "open":
            what = msg.get("what")
            if what == "output":
                d = output.output_dir(self.cfg)
                d.mkdir(parents=True, exist_ok=True)
                subprocess.run(["open", str(d)])
            elif what == "archive":
                d = output.archive_dir(self.cfg)
                d.mkdir(parents=True, exist_ok=True)
                subprocess.run(["open", str(d)])
            elif what == "audio_permission":
                subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture"])
            elif what == "google":
                self.on_connect_google(None)
            elif what == "config":
                self.on_open_config(None)
            elif what == "jobs":
                subprocess.run(["open", str(JOBS_DIR)])
            elif what == "log":
                subprocess.run(["open", str(LOG_DIR / "app.log")])
        elif action == "open_url":
            url = str(msg.get("url") or "")
            if url.startswith(("https://mail.google.com/", "https://calendar.google.com/")):
                subprocess.run(["open", url])
        self.push_console(force=True)

    # ------------------------------------------------------------------ 녹음
    def on_toggle(self, _=None):
        if self.recorder:
            self.stop_recording()
        else:
            self.start_recording()

    def _start_live_session(self) -> None:
        """현재 녹음의 실시간 세션을 시작한다. 실패해도 녹음은 계속한다."""
        if self.live is not None or self.recorder is None or self.job is None:
            return
        try:
            from meetrec.live import LiveSession

            title = (self.job.data.get("meeting") or {}).get("title") or t("미팅", "Meeting")
            attendees = (self.job.data.get("meeting") or {}).get("attendees") or []
            boost = [part for a in attendees
                     for part in (*str(a.get("name") or "").split(), str(a.get("email") or "").split("@")[0]) if part]
            session = LiveSession(
                self.job.dir,
                self.job.file(PCM),
                self.recorder.samplerate,
                self.cfg,
                title,
                lambda: AppHelper.callAfter(self.push_console),
                boost=boost,  # 캘린더 참석자 이름을 받아쓰기 힌트 앞쪽에
                engine=prefs.live_engine(),
            )
            self.live = session
            session.start()
            if self.paused:
                session.set_paused(True)
        except Exception as e:
            self.live = None
            log.exception("실시간 번역 시작 실패")
            self._toast = t("실시간 번역을 시작하지 못했어요", "Could not start live translation")
            notify(i18n.app_name(), t(
                f"실시간 번역을 시작하지 못했습니다: {e}", f"Could not start live translation: {e}"
            ))

    def _stop_live_session(self) -> None:
        session = self.live
        if session is None:
            return
        try:
            session.stop()
        except Exception:
            log.exception("실시간 번역 종료 실패")
        self.live = None

    def _restore_stale_output(self) -> None:
        """앱이 녹음 중에 비정상 종료돼 출력이 다중 출력 기기에 남아 있으면 원래 기기로 돌린다."""
        oc = self.cfg.get("output_switch") or {}
        if self.recorder or not oc.get("enabled") or not audiodev.available():
            return
        try:
            cur = audiodev.current_output()
            if cur.get("name") == oc.get("recording_output") and cur.get("main_uid"):
                audiodev.set_output(cur["main_uid"])
                log.info("남아 있던 녹음용 출력 기기를 원래대로 복구: %s", cur.get("main_name"))
        except audiodev.AudioDevError as e:
            log.warning("출력 기기 복구 확인 실패: %s", e)

    def _audio_devices(self, max_age: float = 3.0) -> list[dict]:
        """연결된 오디오 기기 목록 (몇 초 동안은 캐시)."""
        now = time.monotonic()
        if now - self._devices_at > max_age:
            try:
                self._devices = audiodev.list_devices() if audiodev.available() else []
            except audiodev.AudioDevError as e:
                log.warning("오디오 기기 목록 실패: %s", e)
            self._devices_at = now
        return self._devices

    def _resolve_audio(self, fresh: bool = False, mode: str = "online") -> dict:
        """이번 녹음에 쓸 마이크·듣는 기기 (미팅 형태별 마지막 선택 → 연결 안 됐으면 맥북 기기)."""
        return devices.resolve(
            self._audio_devices(0 if fresh else 3.0), prefs.audio_choice(mode), (self.cfg.get("mic_device") or "").strip()
        )

    def _ensure_input(self, cfg: dict, mic: dict | None = None) -> dict | None:
        """녹음용 통합 기기를 준비한다. 새로 만들었으면 PortAudio에 보일 때까지 잠깐 기다린다."""
        if not cfg.get("auto_devices", True) or not audiodev.available():
            return None
        if mic is None:
            mic = self._resolve_audio(fresh=True)["input"]
        info = audiodev.ensure_input(cfg["input_device"], mic=(mic or {}).get("uid") or cfg.get("mic_device") or "")
        if info.get("created"):
            log.info("통합 기기 생성: %s = %s + %s", cfg["input_device"], info.get("blackhole"), info.get("mic"))
            for _ in range(15):
                try:
                    find_input_device(cfg["input_device"])
                    break
                except DeviceNotFound:
                    time.sleep(0.2)
        return info

    def _switch_output(self, cfg: dict, listen: dict | None = None) -> None:
        """녹음하는 동안 시스템 출력을 '고른 듣는 기기 + BlackHole' 다중 출력 기기로 바꾼다."""
        oc = cfg.get("output_switch") or {}
        if not oc.get("enabled"):
            return
        target = oc.get("recording_output", "")
        if cfg.get("auto_devices", True) and audiodev.available():
            try:
                cur = audiodev.current_output()
                # 녹음 전 출력 (비정상 종료로 다중 출력 기기에 남아 있었으면 그 주 기기)
                before = cur.get("main_uid") if cur.get("name") == target else cur.get("uid")
                before_name = cur.get("main_name") if cur.get("name") == target else cur.get("name")
                info = audiodev.prepare_output(target, main=(listen or {}).get("uid", ""), activate=True)
            except audiodev.AudioDevError as e:
                log.warning("다중 출력 기기 준비 실패: %s", e)
                notify(i18n.app_name(), t(
                    f"{e} 상대방 소리가 녹음되지 않을 수 있어요.",
                    f"{e} The other side may not be recorded.",
                ))
                return
            self.prev_output = before or info["main_uid"]
            self.prev_output_name = before_name or info["main_name"]
            log.info(
                "출력 기기 전환: %s → %s (%s + BlackHole%s)",
                self.prev_output_name, target, info["main_name"], ", 새로 만듦" if info.get("created") else "",
            )
            return
        # 기기를 직접 만들어 쓰는 경우: 만들어 둔 다중 출력 기기로 전환만 한다.
        if not output_switch.available():
            notify(i18n.app_name(), t(
                "SwitchAudioSource가 없어 출력 기기를 자동 전환하지 못했습니다 (brew install switchaudio-osx).",
                "Could not switch the audio output automatically because SwitchAudioSource is missing "
                "(brew install switchaudio-osx).",
            ))
            return
        prev = output_switch.current_output()
        if prev and prev != target:
            if output_switch.set_output(target):
                self.prev_output = self.prev_output_name = prev
                log.info("출력 기기 전환: %s → %s", prev, target)
            else:
                notify(i18n.app_name(), t(
                    f"출력 기기 '{target}'로 전환하지 못했습니다. 상대방 소리가 녹음되지 않을 수 있어요.",
                    f"Could not switch to audio output '{target}'. The other side may not be recorded.",
                ))

    def _restore_output(self) -> None:
        if self.prev_output:
            output_switch.set_output(self.prev_output)
            log.info("출력 기기 복구: %s", self.prev_output_name or self.prev_output)
            self.prev_output = self.prev_output_name = None

    def start_recording(self, meeting: dict | None = None, recipients: list[str] | None = None, mode: str | None = None):
        """녹음 시작. meeting을 주면(콘솔에서 고른 일정·미팅) 캘린더 조회와 이름 묻기를 건너뛴다."""
        if not self._check_mic_permission(prompt=True):
            if dialogs.confirm(
                t("마이크 권한이 꺼져 있습니다", "Microphone access is off"),
                t(
                    "시스템 설정 → 개인정보 보호 및 보안 → 마이크에서 '미팅 녹취(MeetingRecorder)'를 켜 주세요.",
                    "In System Settings → Privacy & Security → Microphone, enable Meeting Recorder.",
                ),
                ok=t("설정 열기", "Open Settings"),
            ):
                subprocess.run(["open", "x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"])
            return
        cfg = load_config()
        self.cfg = cfg
        mode = mode if mode in prefs.MODES else self._detect_mode(fresh=True)[0]  # 단축키: 지금 화상회의 중인지로
        prefs.set_last_mode(mode)
        audio = self._resolve_audio(fresh=True, mode=mode)
        for note in audio["notes"]:
            notify(i18n.app_name(), note)
        capture = self._capture_mode(cfg)
        if capture == "tap":
            # BlackHole 없이: 출력 기기를 건드리지 않고 '맥에서 나는 소리 + 마이크'를 녹음
            job = Job.create()
            builtin = devices.builtin_input(audio["inputs"]) or {}
            rec = TapRecorder(job.file(PCM), (audio["input"] or builtin).get("uid", ""), cfg.get("mix") or {},
                              fallback_mic_uid=builtin.get("uid", ""))
            try:
                rec.start()
            except Exception as e:
                log.exception("녹음 시작 실패")
                job.delete()
                dialogs.info(t("녹음을 시작할 수 없습니다", "Cannot start recording"), f"{e}")
                return
        else:
            try:
                input_info = self._ensure_input(cfg, audio["input"])
            except audiodev.AudioDevError as e:
                log.warning("통합 기기 준비 실패: %s", e)
                dialogs.info(
                    t("녹음용 오디오 기기를 준비하지 못했습니다", "Could not prepare the recording device"),
                    t(
                        f"{e}\n\ndocs/1_BlackHole_설정.md를 확인해 주세요.",
                        f"{e}\n\nSee docs/1_BlackHole_설정.md.",  # i18n: keep
                    ),
                )
                return
            job = Job.create()
            self._switch_output(cfg, audio["output"])
            mix = dict(cfg.get("mix") or {})
            if input_info:  # 통합 기기의 실제 채널 구성 (USB 스테레오 마이크 등)
                mix.update(system_channels=input_info["system_channels"], mic_channels=input_info["mic_channels"])
            rec = Recorder(cfg["input_device"], job.file(PCM), mix)
            try:
                rec.start()
            except Exception as e:
                log.exception("녹음 시작 실패")
                self._restore_output()
                job.delete()
                dialogs.info(
                    t("녹음을 시작할 수 없습니다", "Cannot start recording"),
                    t(
                        f"{e}\n\nBlackHole이 설치돼 있는지 확인해 주세요 (docs/1_BlackHole_설정.md).",
                        f"{e}\n\nMake sure BlackHole is installed (docs/1_BlackHole_설정.md).",  # i18n: keep
                    ),
                )
                return
        job.data["recording"].update(
            started_at=datetime.now().astimezone().isoformat(timespec="seconds"),
            samplerate=rec.samplerate,
            channels=rec.channels,
            device=cfg["input_device"],
            mic=(audio["input"] or {}).get("name"),
            listen=(audio["output"] or {}).get("name"),
            mode=mode,
            capture=capture,
        )
        self._rec_listen_uid = (audio["output"] or {}).get("uid") if capture != "tap" else None
        self._rec_audio = {"input": (audio["input"] or {}).get("name"), "output": (audio["output"] or {}).get("name")}
        job.data["recipients"] = recipients or self._default_recipients()
        if meeting:
            job.data["meeting"] = meeting
        job.save()
        self.recorder, self.job = rec, job
        self.paused = False
        if prefs.live_enabled():
            self._start_live_session()
        self.title = f"{ICON_REC} 00:00"
        self._install_app_menu()
        self.refresh()
        log.info("녹음 시작: %s → %s (%s 미팅, 마이크 %s)", meeting["title"] if meeting else "(일정 확인 중)",
                 ", ".join(job.data["recipients"]), callmode.MODE_LABEL.get(mode, mode), self._rec_audio.get("input") or "-")
        if meeting:
            notify(t("녹음 중", "Recording"), meeting["title"])
        else:
            threading.Thread(target=self._lookup_meeting, args=(job, cfg), daemon=True).start()
        self.push_console()

    def _lookup_meeting(self, job: Job, cfg: dict):
        events, err = None, None
        try:
            src = self._calendar_source()
            if src == "google":
                events = find_current_events(get_credentials(interactive=False), cfg)
            elif src == "mac":
                events = maccal.find_current_events(cfg)
            else:
                events = []  # 캘린더 연결 없음: 미팅명을 묻는다
        except AuthRequired as e:
            err = str(e)
        except Exception as e:
            log.exception("캘린더 조회 실패")
            err = str(e)
        AppHelper.callAfter(self._resolve_meeting, job, events, err)

    def _resolve_meeting(self, job: Job, events: list | None, err: str | None):
        if err:
            notify(i18n.app_name(), t(
                f"캘린더를 확인하지 못했습니다: {err[:100]}",
                f"Could not check the calendar: {err[:100]}",
            ))
        meeting = None
        if events:
            if len(events) == 1:
                meeting = events[0]
            else:
                idx = dialogs.choose_event([_event_label(m) for m in events])
                meeting = events[idx] if idx is not None else None
        if meeting is None:
            started = datetime.fromisoformat(job.data["recording"]["started_at"])
            name = dialogs.ask_meeting_name(t(f"미팅 {started:%H:%M}", f"Meeting {started:%H:%M}"))
            if name is None:
                self._discard(job)
                return
            meeting = manual_meeting(name)
        job.data["meeting"] = meeting
        job.save()
        log.info("미팅 확정: %s (%s)", meeting["title"], meeting["source"])
        if job.status == "awaiting_meeting":  # 미팅명을 정하기 전에 녹음이 이미 끝난 경우
            job.set_status("recorded")
            self.worker.wake()
        elif self.job is job:
            notify(t("녹음 중", "Recording"), meeting["title"])
        self.refresh()

    def _discard(self, job: Job):
        if self.job is job and self.recorder:
            try:
                self.recorder.stop()
            except Exception:
                log.exception("녹음 중지 실패")
            self._stop_live_session()
            self.recorder, self.job = None, None
            self.paused = False
            self._restore_output()
            self._remove_recording_devices()
            self._rec_listen_uid = None
        self.paused = False
        job.delete()
        log.info("녹음 취소: %s", job.id)
        notify(i18n.app_name(), t("녹음을 취소하고 파일을 지웠습니다.", "Recording canceled and file deleted."))
        self._install_app_menu()
        self.refresh()

    def stop_recording(self, reason: str = ""):
        rec, job = self.recorder, self.job
        self.recorder, self.job = None, None
        self.paused = False
        self._warning = None
        self._stall_notified = False
        self._silent_notified = False
        if rec is None or job is None:
            self._stop_live_session()
            return
        try:
            duration = rec.stop()
        except Exception as e:
            log.exception("녹음 종료 중 오류")
            notify(i18n.app_name(), t(f"녹음 저장 중 오류: {e}", f"Error saving recording: {e}"))
            pcm = job.file(PCM)
            duration = (pcm.stat().st_size / 2 / rec.samplerate) if pcm.exists() else 0
        self._stop_live_session()
        self._restore_output()
        self._remove_recording_devices()
        self._rec_listen_uid = None
        ended_at = datetime.now().astimezone().isoformat(timespec="seconds")
        pauses = job.data["recording"].get("pauses") or []
        if pauses and not pauses[-1].get("resumed"):
            pauses[-1]["resumed"] = ended_at
        min_sec = float(self.cfg.get("min_duration_sec", 30))
        if duration < min_sec:
            job.delete()
            log.info("%d초 미만 녹음이라 발송하지 않고 삭제", int(min_sec))
            notify(i18n.app_name(), t(
                f"{int(min_sec)}초 미만 녹음이라 저장하지 않고 지웠어요.",
                f"Recording was shorter than {int(min_sec)} seconds, so it was deleted without saving.",
            ))
            self._install_app_menu()
            self.refresh()
            self.push_console()
            return
        job.data["recording"].update(
            ended_at=ended_at,
            duration_sec=duration,
            audio_check={
                "system_peak": rec.system_peak,
                "mic_peak": rec.mic_peak,
                "system_channels": bool(getattr(rec, "_sys_idx", [])),
                "mic_channels": bool(getattr(rec, "_mic_idx", [])),
                "overflows": rec.overflows,
            },
        )
        if job.data.get("meeting"):
            job.set_status("recorded")
            self.worker.wake()
            prefix = f"{reason} — " if reason else ""
            notify(t("녹음 종료", "Recording stopped"), t(
                f"{prefix}{job.title} ({_fmt_elapsed(duration)}) 전사 후 메일로 보냅니다.",
                f"{prefix}{job.title} ({_fmt_elapsed(duration)}) will be transcribed and emailed.",
            ))
        else:
            job.set_status("awaiting_meeting")
        self._install_app_menu()
        self.refresh()

    def pause_recording(self) -> None:
        if not self.recorder or not self.job or self.paused:
            return
        self.recorder.pause()
        at = datetime.now().astimezone().isoformat(timespec="seconds")
        self.job.data["recording"].setdefault("pauses", []).append({"at": at})
        self.job.save()
        self.paused = True
        if self.live:
            self.live.set_paused(True)
        notify(i18n.app_name(), t("녹음 일시정지", "Recording paused"))
        self._install_app_menu()
        self.refresh()

    def resume_recording(self) -> None:
        if not self.recorder or not self.job or not self.paused:
            return
        try:
            self.recorder.resume()
        except Exception as e:
            log.exception("녹음 다시 시작 실패")
            dialogs.info(t("녹음을 다시 시작할 수 없습니다", "Cannot resume recording"), f"{e}")
            return
        resumed = datetime.now().astimezone().isoformat(timespec="seconds")
        pauses = self.job.data["recording"].setdefault("pauses", [])
        if pauses and not pauses[-1].get("resumed"):
            pauses[-1]["resumed"] = resumed
        self.job.save()
        self.paused = False
        if self.live:
            self.live.set_paused(False)
        notify(i18n.app_name(), t("녹음 다시 시작", "Recording resumed"))
        self._install_app_menu()
        self.refresh()

    def on_pause_toggle(self, _=None) -> None:
        if not self.recorder:
            return
        if self.paused:
            self.resume_recording()
        else:
            self.pause_recording()

    # ------------------------------------------------------------------ 메뉴
    def on_retry(self, _):
        self.worker.retry_all_now()
        notify(i18n.app_name(), t("대기 중인 작업을 다시 시도합니다.", "Retrying waiting jobs."))

    def on_open_config(self, _):
        ensure_config_file()
        subprocess.run(["open", "-t", str(CONFIG_PATH)])

    def on_connect_google(self, _):
        if not has_client_secret():
            path = dialogs.pick_json_file()
            if not path:
                return
            try:
                data = json.loads(open(path, encoding="utf-8").read())
            except Exception:
                dialogs.info(
                    t("파일을 읽을 수 없습니다", "Cannot read file"),
                    t(
                        "Google Cloud 콘솔에서 받은 JSON 파일을 선택해 주세요.",
                        "Select the JSON file from the Google Cloud console.",
                    ),
                )
                return
            if "installed" not in data:
                dialogs.info(
                    t("OAuth 클라이언트 유형이 다릅니다", "Wrong OAuth client type"),
                    t(
                        "애플리케이션 유형을 '데스크톱 앱'으로 만든 OAuth 클라이언트의 JSON 파일이 필요합니다.",
                        "Use an OAuth client JSON file whose application type is 'Desktop app'.",
                    ),
                )
                return
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            shutil.copy(path, CREDENTIALS_PATH)
            os.chmod(CREDENTIALS_PATH, 0o600)
        elif TOKEN_PATH.exists():
            if not dialogs.confirm(
                t("Google 계정 다시 연결", "Reconnect Google account"),
                t("기존 연결을 지우고 다시 승인할까요?", "Remove the existing connection and authorize again?"),
                ok=t("다시 연결", "Reconnect"),
            ):
                return
            TOKEN_PATH.unlink(missing_ok=True)
        notify(i18n.app_name(), t(
            "브라우저에서 Google 계정을 선택하고 권한을 허용해 주세요.",
            "Select your Google account in the browser and allow access.",
        ))
        threading.Thread(target=self._auth_flow, daemon=True).start()

    def _auth_flow(self):
        try:
            creds = get_credentials(interactive=True)
            email = my_address(gmail_service(creds))
            notify(t("Google 계정 연결 완료", "Google account connected"), email)
            self.worker.retry_all_now()
        except Exception as e:
            log.exception("Google 연결 실패")
            notify(t("Google 계정 연결 실패", "Google account connection failed"), str(e)[:150])
        AppHelper.callAfter(self.refresh)

    def on_quit(self, _):
        if self.recorder:
            if not dialogs.confirm(
                t("녹음 중입니다", "Recording in progress"),
                t(
                    "녹음을 저장하고 종료할까요? 다음 실행 때 이어서 처리합니다.",
                    "Save the recording and quit? Processing will resume next time.",
                ),
                ok=t("저장 후 종료", "Save and quit"),
            ):
                return
            self.stop_recording()
        self.prepare_quit()
        rumps.quit_application()


def _single_instance_lock():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fh = open(DATA_DIR / "app.lock", "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        notify(i18n.app_name(), t(
            "이미 실행 중입니다. 메뉴바의 🎙 아이콘을 확인하세요.",
            "Already running. Check the 🎙 icon in the menu bar.",
        ))
        sys.exit(0)
    return fh


def _install_error_logging() -> None:
    """앱 콜백(Objective-C → 파이썬)에서 난 예외가 조용히 사라지지 않도록 로그 파일에 남긴다."""
    try:
        sys.stderr = open(LOG_DIR / "stderr.log", "a", buffering=1, encoding="utf-8")
    except OSError:
        pass
    objc.options.verbose = True  # PyObjC가 콜백 예외의 traceback을 stderr로 출력
    sys.excepthook = lambda t, v, tb: log.error("처리되지 않은 예외", exc_info=(t, v, tb))


def _force_utf8_locale() -> None:
    """로그인 시 자동 실행되면 로캘이 비어 있어 기본 인코딩이 ASCII가 된다. 한글 처리를 위해 UTF-8로 맞춘다."""
    import locale

    for name in ("en_US.UTF-8", "ko_KR.UTF-8", "UTF-8"):
        try:
            locale.setlocale(locale.LC_CTYPE, name)
            return
        except locale.Error:
            continue


def main():
    _force_utf8_locale()
    if "--selftest" in sys.argv:  # 배포용 앱 점검 (화면 없이 실행하고 끝남)
        from meetrec import selftest

        sys.exit(selftest.main(sys.argv))
    if "--ab-test" in sys.argv:  # 녹음 방식 비교 시험 (화면 없이 실행하고 끝남)
        from meetrec import abtest

        sys.exit(abtest.main(sys.argv))
    setup_environment()
    _install_error_logging()
    ensure_config_file()
    global _LOCK
    _LOCK = _single_instance_lock()  # 프로세스가 끝날 때까지 잠금 유지
    import locale

    log.info("앱 시작 (python %s, %s, 인코딩 %s)", sys.version.split()[0], sys.executable, locale.getpreferredencoding(False))
    MeetingRecorderApp().run()


if __name__ == "__main__":
    main()
