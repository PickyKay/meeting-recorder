"""통합 기기(BlackHole + 마이크)에서 녹음해 모노 16bit PCM으로 디스크에 계속 기록한다.

헤더 없는 raw PCM으로 쓰기 때문에 앱이 비정상 종료돼도 그때까지 녹음된 부분은 그대로 남는다.
(샘플레이트는 job.json에 저장해 두고 변환할 때 사용)
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import unicodedata
from pathlib import Path

import numpy as np
import sounddevice as sd

from .i18n import t

log = logging.getLogger(__name__)


class DeviceNotFound(Exception):
    pass


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold().strip()


# 녹음 중인 스트림 수. PortAudio를 다시 초기화하면 열려 있는 스트림이 모두 끊기므로, 녹음 중에는 하지 않는다.
_active_lock = threading.Lock()
_active_streams = 0


def recording_active() -> bool:
    return _active_streams > 0


def _reinit_portaudio() -> None:
    """앱 실행 후 새로 만든 기기도 보이도록 PortAudio를 다시 초기화한다 (녹음 중이 아닐 때만)."""
    if recording_active():
        return
    try:
        sd._terminate()
        sd._initialize()
    except Exception:
        log.debug("PortAudio 재초기화 실패", exc_info=True)


def list_input_devices() -> list[dict]:
    _reinit_portaudio()
    return [
        {"index": i, "name": d["name"], "channels": d["max_input_channels"], "samplerate": d["default_samplerate"]}
        for i, d in enumerate(sd.query_devices())
        if d["max_input_channels"] > 0
    ]


def find_input_device(name: str) -> dict:
    devices = list_input_devices()
    target = _norm(name)
    for d in devices:
        if _norm(d["name"]) == target:
            return d
    for d in devices:
        if target and target in _norm(d["name"]):
            return d
    names = ", ".join(d["name"] for d in devices) or t("(없음)", "(none)")
    names_en = ", ".join(d["name"] for d in devices) or "(none)"
    raise DeviceNotFound(t(f"입력 기기 '{name}'를 찾을 수 없습니다. 현재 입력 기기: {names}",
                           f"Input device '{name}' was not found. Current input devices: {names_en}"))


def build_mixer(channels: int, mix_cfg: dict):
    """(frames, channels) float32 블록을 모노로 섞는 함수와 소스별 채널 인덱스를 돌려준다."""
    sys_idx = [c - 1 for c in (mix_cfg.get("system_channels") or []) if 1 <= c <= channels]
    mic_idx = [c - 1 for c in (mix_cfg.get("mic_channels") or []) if 1 <= c <= channels]
    sys_gain = float(mix_cfg.get("system_gain", 1.0))
    mic_gain = float(mix_cfg.get("mic_gain", 1.0))

    if not sys_idx and not mic_idx:
        log.warning("채널 매핑이 기기와 맞지 않아 모든 채널을 균등하게 섞습니다 (채널 수 %d)", channels)

        def mix(block: np.ndarray) -> np.ndarray:
            return block.mean(axis=1)

        return mix, list(range(channels)), []

    def mix(block: np.ndarray) -> np.ndarray:
        out = np.zeros(block.shape[0], dtype=np.float32)
        if sys_idx:
            out += sys_gain * block[:, sys_idx].mean(axis=1)
        if mic_idx:
            out += mic_gain * block[:, mic_idx].mean(axis=1)
        return out

    return mix, sys_idx, mic_idx


class Recorder:
    def __init__(self, device_name: str, out_path: Path, mix_cfg: dict):
        self.device_name = device_name
        self.out_path = Path(out_path)
        self.mix_cfg = mix_cfg
        self.samplerate = 48000
        self.channels = 0
        self.frames_written = 0
        self.system_peak = 0.0
        self.mic_peak = 0.0
        self._recent = [0.0, 0.0]  # 마지막으로 levels()를 부른 뒤의 (시스템, 마이크) 최대 크기
        self.overflows = 0
        self.started_at: float | None = None
        self._q: queue.Queue = queue.Queue()
        self._stream: sd.InputStream | None = None
        self._writer: threading.Thread | None = None
        self._file = None
        self._error: Exception | None = None
        self.last_audio = time.monotonic()
        self.restarts = 0
        self._counted = False
        self._paused_at: float | None = None
        self._paused_total = 0.0

    # 오디오 스레드: 최대한 가볍게 큐에 넣기만 한다.
    def _callback(self, indata, frames, time_info, status):
        if status and status.input_overflow:
            self.overflows += 1
        self.last_audio = time.monotonic()
        if self.paused:
            return
        self._q.put(indata.copy())

    @property
    def paused(self) -> bool:
        return self._paused_at is not None

    def pause(self) -> None:
        if not self.paused:
            self._paused_at = time.time()

    def resume(self) -> None:
        if self.paused:
            self._paused_total += time.time() - self._paused_at
            self._paused_at = None

    @property
    def stalled_for(self) -> float:
        """마지막으로 오디오가 들어온 뒤 지난 시간(초). 기기가 끊기면 늘어난다."""
        return time.monotonic() - self.last_audio

    def levels(self) -> tuple[float, float]:
        """지난번 호출 뒤의 (시스템 소리, 마이크) 최대 크기 (콘솔 소리 표시용)."""
        sys_now, mic_now = self._recent
        self._recent = [0.0, 0.0]
        return sys_now, mic_now

    def _open_stream(self, dev: dict) -> None:
        self._stream = sd.InputStream(
            device=dev["index"],
            channels=self.channels,
            samplerate=self.samplerate,
            dtype="float32",
            callback=self._callback,
        )
        self._stream.start()
        self.last_audio = time.monotonic()

    def _set_active(self, on: bool) -> None:
        global _active_streams
        with _active_lock:
            if on and not self._counted:
                _active_streams += 1
                self._counted = True
            elif not on and self._counted:
                _active_streams -= 1
                self._counted = False

    def restart_stream(self) -> bool:
        """오디오가 끊긴 스트림을 다시 연다. 끊겨 있던 시간은 무음으로 채워 시간축을 맞춘다."""
        gap = self.stalled_for
        try:
            if self._stream is not None:
                try:
                    self._stream.abort()
                    self._stream.close()
                except Exception:
                    log.debug("끊긴 스트림 닫기 실패", exc_info=True)
            self._set_active(False)
            dev = find_input_device(self.device_name)  # 기기 목록을 새로 읽는다 (이 순간엔 열린 스트림 없음)
            if int(dev["channels"]) != self.channels:
                raise DeviceNotFound(t(f"채널 수가 바뀌었습니다 ({self.channels} → {dev['channels']})",
                                       f"Channel count changed ({self.channels} → {dev['channels']})"))
            frames = int(gap * self.samplerate)
            if frames > 0:
                self._q.put(np.zeros((frames, self.channels), dtype=np.float32))
            self._open_stream(dev)
            self._set_active(True)
            self.restarts += 1
            log.warning("녹음 스트림이 %.0f초 동안 끊겨 다시 연결함 (%d번째)", gap, self.restarts)
            return True
        except Exception:
            log.exception("녹음 스트림 다시 연결 실패")
            return False

    def _write_loop(self):
        try:
            while True:
                block = self._q.get()
                if block is None:
                    break
                if self._sys_idx:
                    sp = float(np.abs(block[:, self._sys_idx]).max())
                    self.system_peak = max(self.system_peak, sp)
                    self._recent[0] = max(self._recent[0], sp)
                if self._mic_idx:
                    mp = float(np.abs(block[:, self._mic_idx]).max())
                    self.mic_peak = max(self.mic_peak, mp)
                    self._recent[1] = max(self._recent[1], mp)
                mono = np.clip(self._mix(block), -1.0, 1.0)
                pcm = (mono * 32767.0).astype("<i2")
                self._file.write(pcm.tobytes())
                self.frames_written += len(pcm)
        except Exception as e:  # 디스크 가득 참 등
            log.exception("녹음 기록 실패")
            self._error = e

    def start(self) -> None:
        dev = find_input_device(self.device_name)
        self.channels = int(dev["channels"])
        self.samplerate = int(dev["samplerate"]) or 48000
        self._mix, self._sys_idx, self._mic_idx = build_mixer(self.channels, self.mix_cfg)
        self.out_path.parent.mkdir(parents=True, exist_ok=True)
        self._file = open(self.out_path, "ab", buffering=1024 * 1024)
        self._writer = threading.Thread(target=self._write_loop, name="pcm-writer", daemon=True)
        self._writer.start()
        self._open_stream(dev)
        self._set_active(True)
        self.started_at = time.time()
        log.info("녹음 시작: %s (%d ch, %d Hz) -> %s", dev["name"], self.channels, self.samplerate, self.out_path)

    def stop(self) -> float:
        """녹음을 멈추고 녹음 길이(초)를 돌려준다."""
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        finally:
            self._set_active(False)
            self._q.put(None)
            if self._writer is not None:
                self._writer.join(timeout=30)
            if self._file is not None:
                self._file.flush()
                self._file.close()
        duration = self.frames_written / float(self.samplerate)
        log.info(
            "녹음 종료: %.1f초, 시스템 최대음량 %.4f, 마이크 최대음량 %.4f, overflow %d",
            duration,
            self.system_peak,
            self.mic_peak,
            self.overflows,
        )
        if self._error:
            raise self._error
        return duration

    @property
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        now = self._paused_at if self._paused_at is not None else time.time()
        return now - self.started_at - self._paused_total
