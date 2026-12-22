"""맥 '캘린더' 앱의 일정 읽기 (EventKit). Google 로그인·Google Cloud 설정 없이 일정을 가져온다.

시스템 설정 → 인터넷 계정에서 Google 계정을 추가해 두면(캘린더 켬) 구글 캘린더 일정도 여기로 들어온다.
처음 한 번 '캘린더 접근' 권한을 묻는다. 결과는 gcal.py와 같은 미팅 정보(dict) 모양.
"""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone

from .i18n import t

log = logging.getLogger(__name__)

STATUS = {0: "not_determined", 1: "restricted", 2: "denied", 3: "authorized", 4: "write_only"}
_RESPONSE = {1: "needsAction", 2: "accepted", 3: "declined", 4: "tentative"}
_ROOM_TYPES = {2, 3}  # 회의실, 장비
_CANCELED = 3

_store = None
_lock = threading.Lock()


def _ek():
    import EventKit

    return EventKit


def _get_store():
    global _store
    with _lock:
        if _store is None:
            _store = _ek().EKEventStore.alloc().init()
        return _store


def status() -> str:
    try:
        ek = _ek()
        return STATUS.get(int(ek.EKEventStore.authorizationStatusForEntityType_(ek.EKEntityTypeEvent)), "unknown")
    except Exception:
        return "unavailable"


def request_access(callback=None) -> None:
    """권한을 묻는다 (처음 한 번 macOS 창이 뜸). 결과는 callback(granted: bool)으로."""
    store = _get_store()

    def done(granted, error):
        log.info("맥 캘린더 접근 권한: %s", bool(granted))
        if callback:
            callback(bool(granted))

    if hasattr(store, "requestFullAccessToEventsWithCompletion_"):  # macOS 14+
        store.requestFullAccessToEventsWithCompletion_(done)
    else:
        store.requestAccessToEntityType_completion_(_ek().EKEntityTypeEvent, done)


def _dt(nsdate) -> datetime:
    return datetime.fromtimestamp(nsdate.timeIntervalSince1970(), tz=timezone.utc).astimezone()


def _email(participant) -> str:
    try:
        url = participant.URL()
        s = str(url.absoluteString()) if url is not None else ""
    except Exception:
        s = ""
    return s[7:].lower() if s.lower().startswith("mailto:") else ""


def to_meeting(ev) -> dict | None:
    """EKEvent → 미팅 정보. 종일·취소·내가 거절한 일정은 None."""
    if ev.isAllDay() or int(ev.status()) == _CANCELED:
        return None
    attendees = []
    for p in ev.attendees() or []:
        if int(p.participantType()) in _ROOM_TYPES:
            continue
        resp = _RESPONSE.get(int(p.participantStatus()), "")
        if p.isCurrentUser() and resp == "declined":
            return None
        email = _email(p)
        if email:
            attendees.append({"email": email, "name": str(p.name() or ""), "response": resp,
                              "self": bool(p.isCurrentUser()), "organizer": False})
    org = ev.organizer()
    organizer = {"email": _email(org), "name": str(org.name() or "")} if org is not None else {"email": "", "name": ""}
    return {
        "source": "calendar",
        "event_id": str(ev.eventIdentifier() or ev.calendarItemIdentifier()),
        "calendar_id": "mac",
        "title": (str(ev.title() or "").strip() or t("(제목 없음)", "(No title)")),
        "start": _dt(ev.startDate()).isoformat(),
        "end": _dt(ev.endDate()).isoformat(),
        "attendees": attendees,
        "organizer": organizer,
        "location": str(ev.location() or ""),
        "conference": "",
        "html_link": "",
    }


def list_events(time_min: datetime, time_max: datetime) -> list[dict]:
    if status() != "authorized":
        return []
    from Foundation import NSDate

    store = _get_store()
    pred = store.predicateForEventsWithStartDate_endDate_calendars_(
        NSDate.dateWithTimeIntervalSince1970_(time_min.timestamp()),
        NSDate.dateWithTimeIntervalSince1970_(time_max.timestamp()),
        None,
    )
    out, seen = [], set()
    for ev in store.eventsMatchingPredicate_(pred) or []:
        m = to_meeting(ev)
        if m and m["event_id"] not in seen:
            seen.add(m["event_id"])
            out.append(m)
    out.sort(key=lambda m: m["start"])
    return out


def find_current_events(cfg: dict, now: datetime | None = None) -> list[dict]:
    """지금 진행 중이거나 곧 시작하는 일정 (진행 중인 것, 그중 최근에 시작한 것이 앞)."""
    now = now or datetime.now().astimezone()
    lookahead = timedelta(minutes=int(cfg["calendar"].get("lookahead_minutes", 10)))
    found = [m for m in list_events(now, now + lookahead)
             if datetime.fromisoformat(m["end"]) > now]

    def key(m):
        start = datetime.fromisoformat(m["start"])
        live = start <= now
        return (0 if live else 1, -start.timestamp() if live else start.timestamp())

    found.sort(key=key)
    return found
