"""메인 스레드에서 띄우는 네이티브 대화상자 (NSAlert)."""

from __future__ import annotations

from AppKit import (
    NSAlert,
    NSAlertFirstButtonReturn,
    NSAlertSecondButtonReturn,
    NSApplication,
    NSMakeRect,
    NSOpenPanel,
    NSPopUpButton,
    NSTextField,
)

from .i18n import t


def _activate() -> None:
    NSApplication.sharedApplication().activateIgnoringOtherApps_(True)


def build_meeting_name(default: str) -> tuple[NSAlert, NSTextField]:
    alert = NSAlert.alloc().init()
    alert.setMessageText_(t("미팅명을 입력하세요", "Enter a meeting name"))
    alert.setInformativeText_(t(
        "지금 진행 중인 캘린더 일정이 없습니다. 녹음은 이미 시작됐어요.",
        "There is no calendar event in progress. Recording has already started.",
    ))
    alert.addButtonWithTitle_(t("확인", "OK"))
    alert.addButtonWithTitle_(t("녹음 취소", "Cancel recording"))
    field = NSTextField.alloc().initWithFrame_(NSMakeRect(0, 0, 320, 24))
    field.setStringValue_(default)
    alert.setAccessoryView_(field)
    alert.window().setInitialFirstResponder_(field)
    return alert, field


def ask_meeting_name(default: str) -> str | None:
    """미팅명 입력. '녹음 취소'를 누르면 None."""
    alert, field = build_meeting_name(default)
    _activate()
    resp = alert.runModal()
    if resp == NSAlertFirstButtonReturn:
        return (field.stringValue() or "").strip() or default
    return None


def choose_event(options: list[str]) -> int | None:
    """일정이 여러 개일 때 선택. 선택한 인덱스, '직접 입력'이면 None."""
    alert = NSAlert.alloc().init()
    alert.setMessageText_(t("어떤 미팅을 녹음하나요?", "Which meeting are you recording?"))
    alert.setInformativeText_(t("지금 진행 중인 일정이 여러 개입니다.", "Several events are in progress."))
    alert.addButtonWithTitle_(t("선택", "Select"))
    alert.addButtonWithTitle_(t("직접 입력", "Enter manually"))
    popup = NSPopUpButton.alloc().initWithFrame_pullsDown_(NSMakeRect(0, 0, 400, 26), False)
    for i, opt in enumerate(options, start=1):
        popup.addItemWithTitle_(f"{i}. {opt}")
    alert.setAccessoryView_(popup)
    _activate()
    resp = alert.runModal()
    if resp == NSAlertFirstButtonReturn:
        return int(popup.indexOfSelectedItem())
    return None


def build_confirm(title: str, message: str, ok: str, cancel: str) -> NSAlert:
    alert = NSAlert.alloc().init()
    alert.setMessageText_(title)
    alert.setInformativeText_(message)
    alert.addButtonWithTitle_(ok)
    if cancel:
        alert.addButtonWithTitle_(cancel)
    return alert


def confirm(title: str, message: str, ok: str | None = None, cancel: str | None = None) -> bool:
    alert = build_confirm(
        title,
        message,
        t("확인", "OK") if ok is None else ok,
        t("취소", "Cancel") if cancel is None else cancel,
    )
    _activate()
    return alert.runModal() == NSAlertFirstButtonReturn


def info(title: str, message: str) -> None:
    confirm(title, message, ok=t("확인", "OK"), cancel="")


def pick_json_file() -> str | None:
    panel = NSOpenPanel.openPanel()
    panel.setTitle_(t(
        "Google Cloud에서 받은 OAuth 클라이언트 JSON 파일을 선택하세요",
        "Select the OAuth client JSON file from Google Cloud",
    ))
    panel.setAllowedFileTypes_(["json"])
    panel.setCanChooseDirectories_(False)
    panel.setAllowsMultipleSelection_(False)
    _activate()
    if panel.runModal() == 1:  # NSModalResponseOK
        return str(panel.URLs()[0].path())
    return None


__all__ = [
    "ask_meeting_name", "build_confirm", "build_meeting_name", "choose_event", "confirm", "info",
    "pick_json_file", "NSAlertSecondButtonReturn",
]
