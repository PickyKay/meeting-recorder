"""BlackHole 없이 녹음 (macOS 14.2+ 시스템 오디오 탭).

meetrec-audiodev의 record 명령을 하위 프로세스로 돌린다. 도우미가 '맥에서 나는 모든 소리 + 마이크'를 섞어
모노 16bit PCM으로 파일 뒤에 이어 쓰고, 1초마다 진행 상황(JSON)을 알려 준다.
출력 기기를 바꾸지 않으므로 녹음 중에도 볼륨 키가 그대로 되고, 회의 앱 스피커 설정과 상관없이 상대방 소리가 녹음된다.

recorder.Recorder와 같은 모양(start/stop/elapsed/stalled_for/restart_stream/peak…)이라 앱에서 그대로 바꿔 쓸 수 있다.
"""

from __future__ import annotations

import json
import logging
import platform
import signal
import subprocess
import threading
import time
from pathlib import Path

from . import audiodev
from .i18n import t

log = logging.getLogger(__name__)


def supported() -> bool:
    """macOS 14.2 이상이고 도우미가 있으면 BlackHole 없이 녹음할 수 있다."""
    try:
        parts = [int(x) for x in platform.mac_ver()[0].split(".")[:2]]
        major, minor = parts[0], (parts[1] if len(parts) > 1 else 0)
    except (ValueError, IndexError):
        return False
    return (major, minor) >= (14, 2) and audiodev.available()


class TapRecorder:
    kind = "tap"

    def __init__(self, out_path: Path, mic_uid: str, mix_cfg: dict, fallback_mic_uid: str = ""):
        self.out_path = Path(out_path)
        self.mic_uid = mic_uid
        self.fallback_mic_uid = fallback_mic_uid  # 고른 마이크가 빠지면(에어팟 연결 끊김 등) 이 마이크로
        self.mix_cfg = mix_cfg or {}
        self.samplerate = 48000
        self.channels = 3  # 시스템 소리(스테레오) + 마이크 → 모노로 섞어 기록
        self.system_peak = 0.0
        self.mic_peak = 0.0
        self.overflows = 0
        self.restarts = 0
        self.restarts_without_audio = 0  # 소리가 한 번도 안 들어온 채 연달아 다시 시작한 횟수
        self.got_audio = False           # 이번 녹음에서 소리(프레임)가 한 번이라도 들어왔는지
        self._sys_idx = [0, 1]  # audio_check 표시용 (시스템·마이크 채널이 있음)
        self._mic_idx = [2]
        self.started_at: float | None = None
        self.last_audio = time.monotonic()
        self._proc: subprocess.Popen | None = None
        self._reader: threading.Thread | None = None
        self._started = threading.Event()
        self._error = ""
        self._last_frames = -1
        self._peak_base = (0.0, 0.0)  # 다시 연결하기 전까지의 최댓값
        self._now = (0.0, 0.0, 0.0)   # (시스템, 마이크, 받은 시각): 최근 1초 소리 크기 (콘솔 표시용)
        self._paused_at: float | None = None
        self._paused_total = 0.0

    # ---------------------------------------------------------------- 하위 프로세스
    def _spawn(self) -> None:
        b = audiodev.binary()
        if b is None:
            raise RuntimeError(t("오디오 도우미(meetrec-audiodev)가 설치되지 않았습니다. 설치 스크립트를 다시 실행해 주세요.",
                                 "Audio helper (meetrec-audiodev) is not installed. Run the install script again."))
        args = [
            str(b), "record", "--out", str(self.out_path), "--mic", self.mic_uid,
            "--sys-gain", str(float(self.mix_cfg.get("system_gain", 1.0))),
            "--mic-gain", str(float(self.mix_cfg.get("mic_gain", 1.0))),
        ]
        self._started.clear()
        self._error = ""
        self._proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
        )
        self._reader = threading.Thread(target=self._read_loop, args=(self._proc,), name="tap-reader", daemon=True)
        self._reader.start()
        if not self._started.wait(timeout=10):
            self._kill()
            raise RuntimeError(self._error or t("녹음 도우미가 시작되지 않았습니다.",
                                                "Recording helper did not start."))
        if self._error:
            raise RuntimeError(self._error)

    def _read_loop(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "error" in ev:
                self._error = audiodev.error_message(ev["error"], ev.get("code", "failed"))
                self._started.set()
                continue
            if ev.get("sr"):
                self.samplerate = int(ev["sr"])
            if "sys_peak" in ev:
                self.system_peak = max(self._peak_base[0], float(ev["sys_peak"]))
                self.mic_peak = max(self._peak_base[1], float(ev["mic_peak"]))
            if "sys_now" in ev:
                self._now = (float(ev["sys_now"]), float(ev["mic_now"]), time.monotonic())
            frames = ev.get("frames")
            if frames is not None and frames != self._last_frames:
                self._last_frames = frames
                self.last_audio = time.monotonic()
                if frames > 0:
                    self.restarts_without_audio = 0
                    self.got_audio = True
            if ev.get("event") == "started":
                self.last_audio = time.monotonic()
                self._started.set()
                log.info("녹음 시작(BlackHole 없음): 마이크 %s, %d Hz -> %s", ev.get("mic"), self.samplerate, self.out_path)
            elif ev.get("event") == "progress" and ev.get("layout") and not getattr(self, "_layout_logged", False):
                self._layout_logged = True
                log.info("녹음 스트림 구성(채널 수): %s", ev.get("layout"))

    def _kill(self) -> None:
        p = self._proc
        if p is None:
            return
        if p.poll() is None:
            try:
                p.send_signal(signal.SIGTERM)
                p.wait(timeout=10)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=5)
        if self._reader is not None:
            self._reader.join(timeout=5)
        self._proc = None

    # ---------------------------------------------------------------- Recorder와 같은 모양
    def start(self) -> None:
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self._spawn()
        self.started_at = time.time()

    @property
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        now = self._paused_at if self._paused_at is not None else time.time()
        return now - self.started_at - self._paused_total

    @property
    def paused(self) -> bool:
        return self._paused_at is not None

    def pause(self) -> None:
        if self.paused:
            return
        self._peak_base = (self.system_peak, self.mic_peak)
        self._paused_at = time.time()
        self._kill()

    def resume(self) -> None:
        if not self.paused:
            return
        try:
            try:
                self._spawn()
            except RuntimeError:
                if not self.fallback_mic_uid or self.fallback_mic_uid == self.mic_uid:
                    raise
                log.warning("마이크(%s)를 쓸 수 없어 %s로 바꿔 계속 녹음", self.mic_uid, self.fallback_mic_uid)
                self.mic_uid = self.fallback_mic_uid
                self._spawn()
        except Exception:
            self._kill()
            raise
        self._paused_total += time.time() - self._paused_at
        self._paused_at = None

    @property
    def frames_written(self) -> int:
        return self.out_path.stat().st_size // 2 if self.out_path.exists() else 0

    def levels(self) -> tuple[float, float]:
        """최근 1초의 (시스템 소리, 마이크) 최대 크기. 도우미 보고가 끊겼으면 0."""
        if self.paused:
            return 0.0, 0.0
        sys_now, mic_now, at = self._now
        if time.monotonic() - at > 3.0:
            return 0.0, 0.0
        return sys_now, mic_now

    @property
    def stalled_for(self) -> float:
        """도우미가 마지막으로 소리를 기록한 뒤 지난 시간(초). 도우미가 죽었으면 크게."""
        if self.paused:
            return 0.0
        if self._proc is None or self._proc.poll() is not None:
            return 999.0
        return time.monotonic() - self.last_audio

    def restart_stream(self) -> bool:
        """녹음 도우미를 다시 띄운다. 끊긴 시간은 무음으로 채워 시간축을 맞춘다."""
        gap = min(time.monotonic() - self.last_audio, 3600.0)
        self._peak_base = (self.system_peak, self.mic_peak)
        self._kill()
        try:
            frames = int(gap * self.samplerate)
            if frames > 0:
                with open(self.out_path, "ab") as f:
                    f.write(b"\x00\x00" * frames)
            try:
                self._spawn()
            except RuntimeError:
                if not self.fallback_mic_uid or self.fallback_mic_uid == self.mic_uid:
                    raise
                log.warning("마이크(%s)를 쓸 수 없어 %s로 바꿔 계속 녹음", self.mic_uid, self.fallback_mic_uid)
                self.mic_uid = self.fallback_mic_uid
                self._spawn()
            self.restarts += 1
            self.restarts_without_audio += 1
            log.warning("녹음 도우미가 %.0f초 동안 멈춰 다시 시작함 (%d번째)", gap, self.restarts)
            return True
        except Exception:
            log.exception("녹음 도우미 다시 시작 실패")
            return False

    def stop(self) -> float:
        self._kill()
        duration = self.frames_written / float(self.samplerate)
        log.info("녹음 종료: %.1f초, 시스템 최대음량 %.4f, 마이크 최대음량 %.4f", duration, self.system_peak, self.mic_peak)
        return duration
