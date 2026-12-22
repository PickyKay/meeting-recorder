"""멈출 수 있는 하위 프로세스 실행 (오디오 압축·변환, Whisper 전사).

노트북을 닫아 잠자기에 들어가면 cancel_all()로 진행 중인 작업을 바로 끝낸다.
잠자기 중에도 macOS가 잠깐씩 깨는 순간(다크 웨이크)에 무거운 작업이 이어지면 배터리가 닳기 때문.
"""

from __future__ import annotations

import subprocess
import threading


class Cancelled(Exception):
    """잠자기 등으로 작업을 일부러 멈춘 경우 (실패가 아니므로 재시도 횟수에 넣지 않는다)."""


_lock = threading.Lock()
_running: set[subprocess.Popen] = set()
_cancelled: set[int] = set()


def run(args: list[str], **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run(capture_output=True, text=True)과 같지만 cancel_all()로 멈출 수 있다."""
    input_text = kwargs.pop("input", None)
    timeout = kwargs.pop("timeout", None)
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    if input_text is not None:
        kwargs["stdin"] = subprocess.PIPE
    p = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, **kwargs)
    with _lock:
        _running.add(p)
    timed_out = None
    try:
        try:
            out, err = p.communicate(input=input_text, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            p.kill()
            out, err = p.communicate()
            timed_out = e
    finally:
        with _lock:
            _running.discard(p)
            was_cancelled = p.pid in _cancelled
            _cancelled.discard(p.pid)
    if was_cancelled:
        raise Cancelled("작업을 멈췄습니다")
    if timed_out is not None:
        raise timed_out
    return subprocess.CompletedProcess(args, p.returncode, out, err)


def cancel_all() -> int:
    """진행 중인 하위 프로세스를 모두 끝낸다. 끝낸 개수를 돌려준다."""
    with _lock:
        procs = list(_running)
        for p in procs:
            _cancelled.add(p.pid)
    for p in procs:
        try:
            p.terminate()
        except ProcessLookupError:
            pass
    for p in procs:
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    return len(procs)
