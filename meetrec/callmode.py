"""미팅 형태 자동 판단: 화상회의 앱이 지금 마이크를 쓰고 있으면 비대면, 아니면 대면.

캘린더에 Google Meet 링크가 있어도 실제로는 대면인 경우가 많아서(캘린더가 링크를 자동으로 붙임),
일정 정보가 아니라 '지금 Google Meet·Teams 등이 켜져 마이크를 쓰는지'로 판단한다.
화상회의를 켜지 않으면 대면(기본값).
"""

from __future__ import annotations

from .i18n import t

# 마이크를 쓰는 프로세스의 번들 ID 앞부분 → 사람이 읽는 이름
# 브라우저는 Google Meet(웹)을 쓰는 경우. Chrome은 오디오를 'com.google.Chrome.helper'에서 받는다.
CALL_APPS: list[tuple[str, str]] = [
    ("com.google.Chrome", "Google Meet (Chrome)"),
    ("com.apple.WebKit", "Google Meet (Safari)"),
    ("com.apple.Safari", "Google Meet (Safari)"),
    ("company.thebrowser", "Google Meet (Arc)"),
    ("com.microsoft.edgemac", "Google Meet (Edge)"),
    ("com.brave.Browser", "Google Meet (Brave)"),
    ("com.naver.Whale", "Google Meet (Whale)"),
    ("org.mozilla.firefox", "Google Meet (Firefox)"),
    ("com.microsoft.teams", "Microsoft Teams"),
    ("us.zoom", "Zoom"),
    ("com.tinyspeck.slackmacgap", "Slack 허들"),  # i18n: keep
    ("com.apple.FaceTime", "FaceTime"),
    ("com.kakao.KakaoTalkMac", "카카오톡 통화"),  # i18n: keep
    ("com.cisco.webex", "Webex"),
]

CALL_APP_NAME_EN = {"Slack 허들": "Slack Huddle", "카카오톡 통화": "KakaoTalk call"}  # i18n: keep

MODE_LABEL = {"online": "비대면", "inperson": "대면"}  # i18n: keep
MODE_LABEL_EN = {"online": "Online", "inperson": "In person"}


def mode_label(mode: str) -> str:
    return t(MODE_LABEL.get(mode, mode), MODE_LABEL_EN.get(mode, mode))


def call_app_name(bundle: str) -> str | None:
    b = (bundle or "").lower()
    for prefix, name in CALL_APPS:
        if b.startswith(prefix.lower()):
            return t(name, CALL_APP_NAME_EN.get(name, name))
    return None


def call_apps(mic_users: list[dict] | None, own_pids: set[int] | None = None) -> list[str] | None:
    """지금 마이크를 쓰는 화상회의 앱 이름들. 확인할 수 없으면 None."""
    if mic_users is None:
        return None
    own = own_pids or set()
    apps: list[str] = []
    for u in mic_users:
        if u.get("pid") in own:
            continue
        name = call_app_name(u.get("bundle", ""))
        if name and name not in apps:
            apps.append(name)
    return apps


def detect(mic_users: list[dict] | None, own_pids: set[int] | None = None) -> tuple[str, str]:
    """(미팅 형태, 이유 문장). mic_users: [{"pid", "bundle"}] (마이크를 쓰는 프로세스)."""
    apps = call_apps(mic_users, own_pids)
    if apps is None:
        return "inperson", t("화상회의 여부를 확인할 수 없어 대면으로 골랐어요",
                             "Couldn't check for a video call, so In person was selected")
    if apps:
        names = ", ".join(apps)
        return "online", t(f"{names}이(가) 마이크를 쓰고 있어 비대면으로 골랐어요",
                           f"{names} is using the microphone, so Online was selected")
    return "inperson", t("화상회의(Google Meet·Teams·Zoom)가 켜져 있지 않아 대면으로 골랐어요",
                         "No video call (Google Meet, Teams, or Zoom) is open, so In person was selected")


def short_reason(mic_users: list[dict] | None, own_pids: set[int] | None = None) -> str:
    """콘솔에 짧게 보일 판단 근거: 'Google Meet (Chrome) 켜짐' / '화상회의 없음'."""
    apps = call_apps(mic_users, own_pids)
    if apps is None:
        return t("확인 불가", "Unavailable")
    short = list(dict.fromkeys(a.split(" (")[0] for a in apps))  # 'Google Meet (Chrome)' → 'Google Meet'
    names = ", ".join(short)
    return t(f"{names} 켜짐", f"{names} open") if short else t("화상회의 없음", "No video call")
