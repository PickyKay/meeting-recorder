"""Google Calendar에서 지금 진행 중인 일정을 찾는다."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from .google_auth import calendar_service
from .i18n import t

log = logging.getLogger(__name__)

_SKIP_EVENT_TYPES = {"workingLocation", "outOfOffice", "focusTime", "birthday"}


def _parse_dt(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _to_meeting(ev: dict, calendar_id: str) -> dict:
    attendees = []
    for a in ev.get("attendees", []) or []:
        if a.get("resource"):
            continue
        attendees.append(
            {
                "email": (a.get("email") or "").lower(),
                "name": a.get("displayName") or "",
                "response": a.get("responseStatus") or "",
                "self": bool(a.get("self")),
                "organizer": bool(a.get("organizer")),
            }
        )
    organizer = ev.get("organizer") or {}
    conf = ""
    for ep in (ev.get("conferenceData") or {}).get("entryPoints", []) or []:
        if ep.get("entryPointType") == "video":
            conf = ep.get("uri") or ""
            break
    return {
        "source": "calendar",
        "event_id": ev.get("id"),
        "calendar_id": calendar_id,
        "title": (ev.get("summary") or t("(제목 없음)", "(No title)")).strip(),
        "start": ev["start"]["dateTime"],
        "end": ev["end"]["dateTime"],
        "attendees": attendees,
        "organizer": {"email": (organizer.get("email") or "").lower(), "name": organizer.get("displayName") or ""},
        "location": ev.get("location") or "",
        "conference": conf or ev.get("hangoutLink") or "",
        "html_link": ev.get("htmlLink") or "",
    }


def list_events(creds, cfg: dict, time_min: datetime, time_max: datetime, max_results: int = 50) -> list[dict]:
    """기간 안에 걸친 일정 (시작 시각 순). 취소·종일·근무위치·거절한 일정은 뺀다."""
    svc = calendar_service(creds)
    found: list[dict] = []
    for cal_id in cfg["calendar"].get("calendar_ids") or ["primary"]:
        resp = (
            svc.events()
            .list(
                calendarId=cal_id,
                timeMin=time_min.isoformat(),
                timeMax=time_max.isoformat(),
                singleEvents=True,
                orderBy="startTime",
                maxResults=max_results,
            )
            .execute()
        )
        for ev in resp.get("items", []):
            if ev.get("status") == "cancelled":
                continue
            if ev.get("eventType") in _SKIP_EVENT_TYPES:
                continue
            if "dateTime" not in ev.get("start", {}):  # 종일 일정 제외
                continue
            me = next((a for a in ev.get("attendees", []) or [] if a.get("self")), None)
            if me and me.get("responseStatus") == "declined":
                continue
            found.append(_to_meeting(ev, cal_id))
    seen, unique = set(), []
    for m in sorted(found, key=lambda m: _parse_dt(m["start"])):
        if m["event_id"] in seen:  # 같은 일정이 여러 캘린더에 있으면 하나만
            continue
        seen.add(m["event_id"])
        unique.append(m)
    return unique


def find_current_events(creds, cfg: dict, now: datetime | None = None) -> list[dict]:
    """지금 진행 중이거나 곧(lookahead_minutes 이내) 시작하는 일정 목록. 진행 중인 것이 앞에 온다."""
    now = now or datetime.now(timezone.utc)
    lookahead = timedelta(minutes=int(cfg["calendar"].get("lookahead_minutes", 10)))
    found = list_events(creds, cfg, now, now + lookahead, max_results=20)

    def sort_key(m: dict):
        start = _parse_dt(m["start"])
        in_progress = start <= now
        # 진행 중인 일정 우선, 그 안에서는 가장 최근에 시작한 것 우선
        return (0 if in_progress else 1, -start.timestamp() if in_progress else start.timestamp())

    found.sort(key=sort_key)
    log.info("현재 일정 %d건", len(found))
    return found


def console_meeting(title: str, attendees: list[str], meeting_id: str = "") -> dict:
    """콘솔에서 만든 미팅 (캘린더에는 넣지 않는다). 참석자 메일 도메인으로 라벨을 정한다."""
    m = manual_meeting(title)
    m["source"] = "console"
    m["event_id"] = meeting_id or None
    m["attendees"] = [{"email": e.lower().strip(), "name": "", "response": ""} for e in attendees if "@" in e]
    return m


def manual_meeting(title: str) -> dict:
    return {
        "source": "manual",
        "event_id": None,
        "calendar_id": None,
        "title": title.strip() or t("미팅", "Meeting"),
        "start": None,
        "end": None,
        "attendees": [],
        "organizer": {"email": "", "name": ""},
        "location": "",
        "conference": "",
        "html_link": "",
    }
