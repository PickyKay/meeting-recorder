"""전역 단축키 (Carbon RegisterEventHotKey).

키 입력 감시(손쉬운 사용/입력 모니터링 권한)가 필요 없는 방식이다. 등록한 조합이 눌렸을 때만 이벤트가 온다.
콜백은 메인 스레드에서 호출된다.
"""

from __future__ import annotations

import ctypes
import logging
from typing import Callable

from .i18n import t

log = logging.getLogger(__name__)

_MODIFIERS = {
    "cmd": 0x0100, "command": 0x0100, "⌘": 0x0100,
    "shift": 0x0200, "⇧": 0x0200,
    "alt": 0x0800, "option": 0x0800, "opt": 0x0800, "⌥": 0x0800,
    "ctrl": 0x1000, "control": 0x1000, "⌃": 0x1000,
}
_MOD_SYMBOL = [(0x1000, "⌃"), (0x0800, "⌥"), (0x0200, "⇧"), (0x0100, "⌘")]

_KEYCODES = {
    "a": 0x00, "s": 0x01, "d": 0x02, "f": 0x03, "h": 0x04, "g": 0x05, "z": 0x06, "x": 0x07,
    "c": 0x08, "v": 0x09, "b": 0x0B, "q": 0x0C, "w": 0x0D, "e": 0x0E, "r": 0x0F, "y": 0x10,
    "t": 0x11, "1": 0x12, "2": 0x13, "3": 0x14, "4": 0x15, "6": 0x16, "5": 0x17, "9": 0x19,
    "7": 0x1A, "8": 0x1C, "0": 0x1D, "o": 0x1F, "u": 0x20, "i": 0x22, "p": 0x23, "l": 0x25,
    "j": 0x26, "k": 0x28, "n": 0x2D, "m": 0x2E, "space": 0x31,
    "f1": 0x7A, "f2": 0x78, "f3": 0x63, "f4": 0x76, "f5": 0x60, "f6": 0x61, "f7": 0x62,
    "f8": 0x64, "f9": 0x65, "f10": 0x6D, "f11": 0x67, "f12": 0x6F,
}


def _fourcc(s: str) -> int:
    return int.from_bytes(s.encode("ascii"), "big")


class _EventHotKeyID(ctypes.Structure):
    _fields_ = [("signature", ctypes.c_uint32), ("id", ctypes.c_uint32)]


class _EventTypeSpec(ctypes.Structure):
    _fields_ = [("eventClass", ctypes.c_uint32), ("eventKind", ctypes.c_uint32)]


_HANDLER = ctypes.CFUNCTYPE(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p)


def parse(spec: str) -> tuple[int, int, str]:
    """'ctrl+alt+cmd+r' → (keycode, modifiers, '⌃⌥⌘R')"""
    tokens = [t.strip().lower() for t in spec.replace("-", "+").split("+") if t.strip()]
    mods, key = 0, None
    for token in tokens:
        if token in _MODIFIERS:
            mods |= _MODIFIERS[token]
        elif token in _KEYCODES:
            key = token
        else:
            raise ValueError(t(f"알 수 없는 키: {token}", f"Unknown key: {token}"))
    if key is None or mods == 0:
        raise ValueError(t(
            "단축키는 수정키(ctrl/alt/cmd/shift) 하나 이상과 일반 키 하나가 필요합니다",
            "The shortcut needs at least one modifier (ctrl/alt/cmd/shift) and one regular key.",
        ))
    label = "".join(sym for bit, sym in _MOD_SYMBOL if mods & bit) + key.upper()
    return _KEYCODES[key], mods, label


class GlobalHotKey:
    def __init__(self, spec: str, callback: Callable[[], None]):
        self.keycode, self.mods, self.label = parse(spec)
        self.callback = callback
        self._ref = ctypes.c_void_p()
        self._handler_ref = ctypes.c_void_p()
        self._cfunc = None

    def register(self) -> None:
        carbon = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/Carbon.framework/Carbon")
        carbon.GetApplicationEventTarget.restype = ctypes.c_void_p
        carbon.InstallEventHandler.argtypes = [
            ctypes.c_void_p, _HANDLER, ctypes.c_ulong, ctypes.POINTER(_EventTypeSpec),
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p),
        ]
        carbon.InstallEventHandler.restype = ctypes.c_int32
        carbon.RegisterEventHotKey.argtypes = [
            ctypes.c_uint32, ctypes.c_uint32, _EventHotKeyID, ctypes.c_void_p,
            ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p),
        ]
        carbon.RegisterEventHotKey.restype = ctypes.c_int32

        def _on_event(_call_ref, _event, _user):
            try:
                self.callback()
            except Exception:
                log.exception("단축키 콜백 오류")
            return 0

        self._cfunc = _HANDLER(_on_event)  # GC 방지를 위해 보관
        target = carbon.GetApplicationEventTarget()
        spec = _EventTypeSpec(_fourcc("keyb"), 5)  # kEventClassKeyboard, kEventHotKeyPressed
        err = carbon.InstallEventHandler(target, self._cfunc, 1, ctypes.byref(spec), None, ctypes.byref(self._handler_ref))
        if err != 0:
            raise OSError(t(f"InstallEventHandler 실패 ({err})", f"InstallEventHandler failed ({err})"))
        hk_id = _EventHotKeyID(_fourcc("MRec"), 1)
        err = carbon.RegisterEventHotKey(self.keycode, self.mods, hk_id, target, 0, ctypes.byref(self._ref))
        if err != 0:
            raise OSError(t(
                f"단축키 등록 실패 ({err}) — 다른 앱이 같은 조합을 쓰고 있을 수 있습니다",
                f"Could not register shortcut ({err}) — another app may be using it.",
            ))
        log.info("전역 단축키 등록: %s", self.label)
