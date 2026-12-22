"""콘솔 창: 앱 안의 창(WKWebView)에 console.html을 띄우고 파이썬과 메시지를 주고받는다.

파이썬 → 화면: push(state)  → window.render(state)
화면 → 파이썬: window.webkit.messageHandlers.meetrec.postMessage(JSON 문자열) → on_message(dict)
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Callable

import objc
from AppKit import (
    NSApplication,
    NSBackingStoreBuffered,
    NSMakeRect,
    NSMakeSize,
    NSWindow,
    NSWindowStyleMaskClosable,
    NSWindowStyleMaskMiniaturizable,
    NSWindowStyleMaskResizable,
    NSWindowStyleMaskTitled,
)
from Foundation import NSURL, NSObject
from WebKit import WKUserContentController, WKWebView, WKWebViewConfiguration

from . import i18n

log = logging.getLogger(__name__)

HTML_PATH = Path(__file__).with_name("console.html")


class ConsoleBridge(NSObject, protocols=[objc.protocolNamed("WKScriptMessageHandler")]):
    def initWithCallback_(self, callback):
        self = objc.super(ConsoleBridge, self).init()
        if self is None:
            return None
        self._callback = callback
        return self

    @objc.typedSelector(b"v@:@@")
    def userContentController_didReceiveScriptMessage_(self, controller, message):
        try:
            data = json.loads(str(message.body()))
            if isinstance(data, dict):
                self._callback(data)
        except Exception:
            log.exception("콘솔 메시지 처리 실패")


class ConsoleWindow:
    def __init__(self, on_message: Callable[[dict], None]):
        self._on_message = on_message
        self._ready = False
        self._last_json = ""

        style = (
            NSWindowStyleMaskTitled | NSWindowStyleMaskClosable | NSWindowStyleMaskMiniaturizable | NSWindowStyleMaskResizable
        )
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            NSMakeRect(0, 0, 560, 640), style, NSBackingStoreBuffered, False
        )
        self.window.setTitle_(i18n.app_name())
        self.window.setReleasedWhenClosed_(False)  # 닫으면 숨기기만
        self.window.setMinSize_(NSMakeSize(440, 420))
        self.window.setFrameAutosaveName_("MeetingRecorderConsole2")  # 간결한 화면(2026-12)부터 새 크기로 시작
        self.window.center()

        controller = WKUserContentController.alloc().init()
        self._bridge = ConsoleBridge.alloc().initWithCallback_(self._handle)
        controller.addScriptMessageHandler_name_(self._bridge, "meetrec")
        conf = WKWebViewConfiguration.alloc().init()
        conf.setUserContentController_(controller)
        self.webview = WKWebView.alloc().initWithFrame_configuration_(self.window.contentView().bounds(), conf)
        self.webview.setAutoresizingMask_(18)  # 가로·세로로 늘어나기
        self.webview.setValue_forKey_(False, "drawsBackground")
        self.window.setContentView_(self.webview)
        url = NSURL.fileURLWithPath_(str(HTML_PATH))
        self.webview.loadFileURL_allowingReadAccessToURL_(url, url.URLByDeletingLastPathComponent())

    # ---------------------------------------------------------------- 화면 ↔ 파이썬
    def _handle(self, data: dict) -> None:
        if data.get("action") == "ready":
            self._ready = True
            self._last_json = ""
        self._on_message(data)

    def push(self, state: dict, force: bool = False) -> None:
        if not self._ready:
            return
        payload = json.dumps(state, ensure_ascii=False)
        if payload == self._last_json and not force:
            return
        self._last_json = payload
        self.webview.evaluateJavaScript_completionHandler_(f"window.render && window.render({payload})", None)

    # ---------------------------------------------------------------- 창
    def show(self) -> None:
        NSApplication.sharedApplication().activateIgnoringOtherApps_(True)
        self.window.makeKeyAndOrderFront_(None)

    def set_title(self, text: str) -> None:
        self.window.setTitle_(text)

    def is_visible(self) -> bool:
        return bool(self.window.isVisible())
