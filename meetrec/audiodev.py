"""CoreAudio 도우미(meetrec-audiodev) 호출.

오디오 MIDI 설정에서 손으로 만들던 기기 두 개를 앱이 직접 만들고 맞춘다.
  - MeetingRec Input  : BlackHole(채널 1,2) + 마이크(채널 3) 통합 기기 → 녹음용
  - MeetingRec Output : '지금 쓰는 출력 기기 + BlackHole' 다중 출력 기기 → 녹음하는 동안만 시스템 출력으로 사용
    (스피커를 쓰다가 에어팟을 끼면 다음 녹음 때 '에어팟 + BlackHole'로 다시 만든다)

도우미 바이너리는 install.sh가 tools/audiodev.swift를 컴파일해 ~/.meeting-recorder/bin에 둔다.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
from pathlib import Path

from meetrec.config import AUDIODEV_BIN, BUNDLE_RESOURCES, SRC_DIR
from meetrec.i18n import t

log = logging.getLogger(__name__)

INPUT_UID = "com.picky.meetingrec.input"
OUTPUT_UID = "com.picky.meetingrec.output"


class AudioDevError(Exception):
    def __init__(self, message: str, code: str = "failed"):
        super().__init__(message)
        self.code = code


_ERROR_EN = {
    "no_blackhole": "BlackHole is not installed. Run 'brew install blackhole-2ch' in Terminal.",
    "no_mic": "Microphone was not found.",
    "no_output": "Output device was not found.",
    "no_input": "Input device was not found.",
    "tap_failed": "Could not create the system audio tap.",
    "agg_failed": "Could not create the aggregate recording device.",
    "unsupported": "This feature is not supported on this version of macOS.",
    "no_volume": "Volume cannot be changed for this device.",
    "usage": "The audio device helper received an invalid command.",
}


def error_message(message: str, code: str) -> str:
    if code not in _ERROR_EN:
        return message
    name_match = re.search(r"'([^']+)'", message)
    name = name_match.group(1) if name_match else ""
    status_match = re.search(r"OSStatus\s+(-?\d+)", message)
    status = f" (OSStatus {status_match.group(1)})" if status_match else ""
    if code == "no_mic":
        english = f"Microphone '{name}' was not found." if name else "No usable microphone was found."
    elif code == "no_output":
        english = f"Output device '{name}' was not found." if name else "No usable output device was found."
    elif code == "no_input":
        english = f"Input device '{name}' was not found." if name else _ERROR_EN[code]
    elif code == "no_volume" and name:
        english = f"Volume cannot be changed for '{name}'."
    elif code == "tap_failed":
        english = _ERROR_EN[code].rstrip(".") + status + "."
    elif code == "agg_failed":
        english = _ERROR_EN[code].rstrip(".") + status + "."
    elif code == "unsupported" and message.startswith("BlackHole 없는 녹음"):  # i18n: keep
        english = "Recording without BlackHole requires macOS 14.2 or later."
    elif code == "unsupported" and "마이크 사용 앱" in message:  # i18n: keep
        english = "Apps using the microphone cannot be checked on this version of macOS."
    else:
        english = _ERROR_EN[code]
    return t(message, english)


def binary() -> Path | None:
    candidates = [AUDIODEV_BIN, SRC_DIR / "build" / "meetrec-audiodev"]
    if BUNDLE_RESOURCES:  # DMG로 배포한 앱: 번들 안의 도우미를 먼저
        candidates.insert(0, BUNDLE_RESOURCES / "bin" / "meetrec-audiodev")
    if os.environ.get("MEETREC_AUDIODEV"):
        candidates.insert(0, Path(os.environ["MEETREC_AUDIODEV"]))
    for p in candidates:
        if p.is_file() and os.access(p, os.X_OK):
            return p
    return None


def available() -> bool:
    return binary() is not None


def _run(*args: str, timeout: float = 20):
    b = binary()
    if b is None:
        raise AudioDevError(t("오디오 도우미(meetrec-audiodev)가 설치되지 않았습니다. ./install.sh를 다시 실행해 주세요.",
                              "Audio helper (meetrec-audiodev) is not installed. Run ./install.sh again."), "missing")
    try:
        r = subprocess.run([str(b), *args], capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired:
        raise AudioDevError(t("오디오 도우미가 응답하지 않습니다.", "Audio helper is not responding."), "timeout") from None
    lines = r.stdout.strip().splitlines()
    try:
        data = json.loads(lines[-1]) if lines else None
    except json.JSONDecodeError:
        data = None
    if data is None:
        detail = (r.stderr or r.stdout).strip()[-300:]
        raise AudioDevError(t(f"오디오 도우미 오류: {detail}", f"Audio helper error: {detail}"))
    if r.returncode != 0 or (isinstance(data, dict) and "error" in data):
        err = data if isinstance(data, dict) else {}
        code = err.get("code", "failed")
        message = err.get("error") or t("알 수 없는 오류", "Unknown error")
        raise AudioDevError(error_message(message, code), code)
    return data


def list_devices() -> list[dict]:
    return _run("list")


def current_output() -> dict:
    """현재 시스템 출력 기기. 통합/다중 기기면 main_name/main_uid(실제로 소리 나는 기기)도 들어 있다."""
    return _run("current-output")


def set_output(device: str) -> dict:
    """이름 또는 UID로 시스템 출력 기기를 바꾼다."""
    return _run("set-output", "--device", device)


def ensure_input(name: str, mic: str = "", recreate: bool = False) -> dict:
    """녹음용 통합 기기를 없으면 만들고, 구성(BlackHole → 마이크 순)이 다르면 다시 만든다."""
    args = ["ensure-input", "--name", name, "--uid", INPUT_UID]
    if mic:
        args += ["--mic", mic]
    if recreate:
        args.append("--recreate")
    return _run(*args)


def prepare_output(name: str, main: str = "", activate: bool = True) -> dict:
    """'현재 출력 기기 + BlackHole' 다중 출력 기기를 맞추고(activate면) 시스템 출력을 그쪽으로 바꾼다.

    돌려주는 main_name이 녹음 후 되돌릴 원래 출력 기기다.
    """
    args = ["prepare-output", "--name", name, "--uid", OUTPUT_UID]
    if main:
        args += ["--main", main]
    if activate:
        args.append("--activate")
    return _run(*args)


def remove(name: str, uid: str) -> bool:
    """통합/다중 기기를 지운다 (녹음이 끝나면 소리 설정 목록에 남지 않도록)."""
    return bool(_run("remove", "--name", name, "--uid", uid).get("removed"))


def current_input() -> dict:
    return _run("current-input")


def set_input(device: str) -> dict:
    return _run("set-input", "--device", device)


def volume(device: str, value: float | None = None) -> float | None:
    """출력 기기 볼륨(0~1). value를 주면 바꾼다. 볼륨이 없는 기기면 None."""
    args = ["volume", "--device", device]
    if value is not None:
        args += ["--set", f"{max(0.0, min(1.0, value)):.3f}"]
    v = _run(*args).get("volume")
    return float(v) if v is not None else None


def mic_users() -> list[dict] | None:
    """지금 마이크를 쓰고 있는 프로세스 [{pid, bundle}]. 확인할 수 없는 macOS면 None."""
    try:
        return _run("mic-users", timeout=5)
    except AudioDevError as e:
        if e.code != "unsupported":
            raise
        return None
