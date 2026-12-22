"""메일 본문·첨부 구성, Gmail 발송, 라벨 부착과 확인."""

from __future__ import annotations

import io
import logging
import re
import time
from datetime import datetime
from urllib.parse import quote, unquote
from email import policy
from email.message import EmailMessage
from pathlib import Path

from googleapiclient.errors import HttpError
from googleapiclient.http import MediaIoBaseUpload

from . import i18n, summary
from .i18n import t

log = logging.getLogger(__name__)

GROUP_HEADER = "X-Meeting-Recorder-Group"  # 받는 쪽 앱이 '미팅녹취/그룹' 라벨을 붙이는 표시

_WEEKDAYS = "월화수목금토일"  # i18n: keep
_WEEKDAYS_EN = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RESPONSE_KO = {"accepted": "수락", "declined": "거절", "tentative": "미정", "needsAction": "응답 없음"}  # i18n: keep
_RESPONSE_EN = {"accepted": "accepted", "declined": "declined", "tentative": "tentative", "needsAction": "no response"}


def _dt(s: str | None) -> datetime | None:
    if not s:
        return None
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone()


def _fmt_day(d: datetime) -> str:
    return t(f"{d:%Y-%m-%d} ({_WEEKDAYS[d.weekday()]})", f"{d:%Y-%m-%d} ({_WEEKDAYS_EN[d.weekday()]})")


def _fmt_dur(sec: float) -> str:
    sec = int(round(sec))
    h, m, s = sec // 3600, sec % 3600 // 60, sec % 60
    return t(f"{h}시간 {m}분 {s}초" if h else f"{m}분 {s}초",
             f"{h}h {m}m {s}s" if h else f"{m}m {s}s")


def safe_filename(s: str, limit: int = 60) -> str:
    s = re.sub(r'[\\/:*?"<>|\n\r\t]+', " ", s).strip()
    s = re.sub(r"\s+", "_", s)
    return s[:limit] or t("미팅", "Meeting")


def subject_for(job: dict, part: int, total: int) -> str:
    date = _dt(job["recording"]["started_at"])
    subject = t(f"[미팅녹취] {job['meeting']['title']} | {date:%Y-%m-%d}",
                f"[Meeting Recorder] {job['meeting']['title']} | {date:%Y-%m-%d}")
    if total > 1:
        subject += f" ({part}/{total})"
    return subject


def meeting_info_text(job: dict, label_names: list[str]) -> str:
    m = job["meeting"]
    rec = job["recording"]
    rs, re_ = _dt(rec["started_at"]), _dt(rec.get("ended_at"))
    lines = [t(f"미팅명: {m['title']}", f"Meeting: {m['title']}")]
    s, e = _dt(m.get("start")), _dt(m.get("end"))
    if s and e:
        lines.append(t(f"일정: {_fmt_day(s)} {s:%H:%M}–{e:%H:%M}",
                       f"Schedule: {_fmt_day(s)} {s:%H:%M}–{e:%H:%M}"))
    elif m.get("source") == "console":
        lines.append(t("일정: 콘솔에서 만든 미팅 (캘린더 일정 없음)",
                       "Schedule: Meeting created in console (no calendar event)"))
    else:
        lines.append(t("일정: 캘린더 일정 없음 (직접 입력)",
                       "Schedule: No calendar event (entered manually)"))
    rec_line = t(f"녹음: {_fmt_day(rs)} {rs:%H:%M}", f"Recording: {_fmt_day(rs)} {rs:%H:%M}")
    if re_:
        rec_line += f"–{re_:%H:%M}"
    rec_line += f" ({_fmt_dur(rec.get('duration_sec', 0))})"
    lines.append(rec_line)
    pauses = rec.get("pauses") or []
    if pauses:
        paused_sec = sum(
            max(0.0, (_dt(pause.get("resumed")) - _dt(pause.get("at"))).total_seconds())
            for pause in pauses
            if _dt(pause.get("at")) and _dt(pause.get("resumed"))
        )
        lines.append(t(
            f"일시정지: {len(pauses)}번, 합계 {_fmt_dur(paused_sec)}",
            f"Paused: {len(pauses)} time(s), {_fmt_dur(paused_sec)} in total",
        ))

    org = m.get("organizer") or {}
    if org.get("email"):
        value = f"{org.get('name') or org['email']} <{org['email']}>"
        lines.append(t(f"주최자: {value}", f"Organizer: {value}"))
    attendees = m.get("attendees") or []
    if attendees:
        lines.append(t(f"참석자 ({len(attendees)}명):", f"Attendees ({len(attendees)}):"))
        for a in attendees:
            name = a.get("name") or a["email"].split("@")[0]
            response = a.get("response", "")
            resp = t(_RESPONSE_KO.get(response, response), _RESPONSE_EN.get(response, response))
            lines.append(f"  - {name} <{a['email']}>" + (f" ({resp})" if resp else ""))
    if m.get("location"):
        lines.append(t(f"장소: {m['location']}", f"Location: {m['location']}"))
    if m.get("conference"):
        lines.append(t(f"화상회의: {m['conference']}", f"Video call: {m['conference']}"))
    if m.get("html_link"):
        lines.append(t(f"캘린더: {m['html_link']}", f"Calendar: {m['html_link']}"))
    if label_names:
        joined = ", ".join(label_names)
        lines.append(t(f"라벨: {joined}", f"Label: {joined}"))
    tr = job.get("transcript") or {}
    if tr.get("language"):
        from .transcribe import language_name

        name = language_name(tr["language"])
        how_ko = " (문장마다 자동 판별)" if tr.get("mixed") else (" (자동 판별)" if tr.get("auto") else "")  # i18n: keep
        how_en = " (auto-detected per sentence)" if tr.get("mixed") else (" (auto-detected)" if tr.get("auto") else "")
        lines.append(t(f"전사 언어: {name}{how_ko}", f"Transcription language: {name}{how_en}"))

    check = rec.get("audio_check") or {}
    warnings = []
    online = rec.get("mode", "online") == "online"  # 대면 미팅이면 맥에서 나는 소리가 없는 게 정상
    if online and check.get("system_channels") and check.get("system_peak", 1) < 1e-4:
        if rec.get("capture") == "tap":
            warnings.append(t("화상회의 상대방 소리가 녹음되지 않았습니다. 시스템 설정 → 개인정보 보호 및 보안 → "
                              "'화면 및 시스템 오디오 녹음'에서 '미팅 녹취'가 켜져 있는지 확인해 주세요.",
                              "The other participants' audio was not recorded. In System Settings → Privacy & Security → "
                              f"Screen & System Audio Recording, check that {i18n.app_name()} is enabled."))
        else:
            warnings.append(t("시스템 소리(상대방 음성)가 녹음되지 않았습니다. 출력 기기가 다중 출력 기기였는지 확인해 주세요.",
                              "System audio (other participants) was not recorded. Check that the output device was the multi-output device."))
    if check.get("mic_channels") and check.get("mic_peak", 1) < 1e-4:
        warnings.append(t("마이크 소리가 녹음되지 않았습니다. 통합 기기의 마이크 설정을 확인해 주세요.",
                          "Microphone audio was not recorded. Check the aggregate device's microphone settings."))
    if warnings:
        lines.append("")
        lines += [f"⚠️ {w}" for w in warnings]
    return "\n".join(lines)


def token_for(job_id: str, part: int, total: int) -> str:
    return f"MRJOB {job_id} {part}of{total}"


def build_message(
    *,
    job: dict,
    my_email: str,
    part: int,
    to_email: str | list[str] = "",
    total: int,
    audio_path: Path | None,
    audio_filename: str,
    transcript_path: Path | None,
    transcript_filename: str,
    transcript_text: str,
    label_names: list[str],
    groups: list[str] | tuple[str, ...] = (),
) -> EmailMessage:
    msg = EmailMessage(policy=policy.SMTP)
    msg["From"] = my_email
    if isinstance(to_email, (list, tuple)):
        to_email = ", ".join(e for e in to_email if e)
    msg["To"] = to_email or my_email
    msg["Subject"] = subject_for(job, part, total)
    if groups:  # 한글 그룹명도 헤더에 그대로 들어가도록 퍼센트 인코딩
        msg[GROUP_HEADER] = ", ".join(quote(g.lstrip("#"), safe="") for g in groups)

    info = meeting_info_text(job, label_names)
    token = token_for(job["id"], part, total)
    if part == 1:
        body = f"{info}\n\n"
        if total > 1:
            body += t(f"※ 오디오가 커서 {total}통으로 나눠 보냅니다. 이 메일은 1/{total}입니다.\n\n",
                      f"※ The recording is split across {total} emails because it is large. This is email 1/{total}.\n\n")
        summary_text = summary.format_text(job.get("summary"), i18n.lang())
        if summary_text:
            body += f"{summary_text}\n\n"
        body += t("──────────── 전사문 ────────────\n\n",
                  "──────────── Transcript ────────────\n\n")
        body += transcript_text
    else:
        body = t(
            f"{job['meeting']['title']} 녹음 파일 {part}/{total}입니다.\n"
            f"일정 정보와 전사문은 1/{total} 메일에 있습니다.\n\n{info}",
            f"Recording for {job['meeting']['title']}, part {part}/{total}.\n"
            f"Schedule information and transcript are in email 1/{total}.\n\n{info}",
        )
    body += t(f"\n\n--\n자동 발송: 미팅 녹취 앱 ({token})\n",
              f"\n\n--\nSent automatically by Meeting Recorder ({token})\n")
    msg.set_content(body, charset="utf-8")

    if audio_path is not None:  # 녹음 파일을 보관하지 않으면(기본) 전사문만 첨부
        msg.add_attachment(audio_path.read_bytes(), maintype="audio", subtype="mp4", filename=audio_filename)
    if transcript_path is not None:
        msg.add_attachment(
            transcript_path.read_bytes(), maintype="text", subtype="plain", filename=transcript_filename
        )
    return msg


def attachment_size(msg: EmailMessage) -> int:
    total = 0
    for part in msg.iter_attachments():
        total += len(part.get_payload(decode=True) or b"")
    return total


# ---------------- Gmail API ----------------

def _execute(req, retries: int = 3):
    """일시적 오류(429/5xx)는 짧게 재시도한다. 그래도 실패하면 예외 → 작업 단위 재시도로 넘어간다."""
    for i in range(retries):
        try:
            return req.execute()
        except HttpError as e:
            status = getattr(e.resp, "status", 0)
            if status in (429, 500, 502, 503, 504) and i < retries - 1:
                time.sleep(2 ** (i + 1))
                continue
            raise


def my_address(service) -> str:
    return _execute(service.users().getProfile(userId="me"))["emailAddress"]


def send(service, msg: EmailMessage) -> str:
    raw = msg.as_bytes()
    media = MediaIoBaseUpload(io.BytesIO(raw), mimetype="message/rfc822", resumable=True)
    res = service.users().messages().send(userId="me", body={}, media_body=media).execute()
    log.info("발송 완료: %s (%.1fMB)", res["id"], len(raw) / 1e6)
    return res["id"]


def find_sent(service, token: str) -> str | None:
    """이전 시도에서 이미 보냈는지(발송 후 상태 저장 전에 앱이 꺼진 경우) 확인한다."""
    res = _execute(service.users().messages().list(userId="me", q=f'in:sent "{token}"', maxResults=5))
    msgs = res.get("messages") or []
    return msgs[0]["id"] if msgs else None


def ensure_labels(service, names: list[str]) -> dict[str, str]:
    """라벨이 없으면 만든다. 하위 라벨보다 상위 라벨을 먼저 만든다."""
    existing = {
        lb["name"].casefold(): lb["id"] for lb in _execute(service.users().labels().list(userId="me")).get("labels", [])
    }
    wanted: list[str] = []
    for n in names:
        parts = n.split("/")
        for i in range(1, len(parts) + 1):
            p = "/".join(parts[:i])
            if p not in wanted:
                wanted.append(p)
    out: dict[str, str] = {}
    for n in wanted:
        key = n.casefold()
        if key not in existing:
            try:
                lb = _execute(
                    service.users()
                    .labels()
                    .create(
                        userId="me",
                        body={"name": n, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
                    )
                )
                existing[key] = lb["id"]
                log.info("라벨 생성: %s", n)
            except HttpError as e:
                if getattr(e.resp, "status", 0) != 409:
                    raise
                existing = {
                    lb["name"].casefold(): lb["id"]
                    for lb in _execute(service.users().labels().list(userId="me")).get("labels", [])
                }
        out[n] = existing[key]
    return {n: out[n] for n in names}


def group_label(root: str, group: str) -> str:
    """'#team-room' → '미팅녹취/team-room'"""
    return f"{root}/{group.lstrip('#').replace('/', '-')}"


def label_received(service, root: str, days: int = 30, limit: int = 50) -> int:
    """다른 팀원의 앱이 보낸 전사문(받은 메일)에도 '미팅녹취' 라벨과, 그룹으로 받았으면 '미팅녹취/그룹' 라벨을 붙인다.

    보낸 쪽 앱은 자기 메일함에만 라벨을 붙일 수 있어서, 받는 쪽 앱이 자기 메일함을 정리한다.
    자동 발송 표시(MRJOB)가 있는 메일만 본다. 붙인 메일 수를 돌려준다."""
    q = (f'"MRJOB" {{subject:"[미팅녹취]" subject:"[Meeting Recorder]"}} '  # i18n: keep
         f'-in:sent -label:{root.replace(" ", "-")} newer_than:{days}d')
    res = _execute(service.users().messages().list(userId="me", q=q, maxResults=limit))
    ids = [m["id"] for m in res.get("messages") or []]
    done = 0
    cache: dict[tuple[str, ...], list[str]] = {}
    for mid in ids:
        m = _execute(
            service.users().messages().get(userId="me", id=mid, format="metadata", metadataHeaders=[GROUP_HEADER])
        )
        headers = {h["name"].lower(): h["value"] for h in (m.get("payload") or {}).get("headers") or []}
        names = [root] + [
            group_label(root, unquote(g.strip())) for g in headers.get(GROUP_HEADER.lower(), "").split(",") if g.strip()
        ]
        key = tuple(dict.fromkeys(names))
        if key not in cache:
            cache[key] = list(dict.fromkeys(ensure_labels(service, list(key)).values()))
        label_ids = cache[key]
        if set(label_ids) - set(m.get("labelIds") or []):
            apply_labels(service, mid, label_ids)
            done += 1
    if done:
        log.info("받은 전사문 %d통에 라벨을 붙였어요", done)
    return done


def apply_labels(service, message_id: str, label_ids: list[str]) -> None:
    _execute(service.users().messages().modify(userId="me", id=message_id, body={"addLabelIds": label_ids}))


def verify(service, message_id: str, label_ids: list[str]) -> bool:
    msg = _execute(service.users().messages().get(userId="me", id=message_id, format="minimal"))
    have = set(msg.get("labelIds") or [])
    ok = "SENT" in have and set(label_ids).issubset(have)
    if not ok:
        log.warning("메일 확인 실패 %s: labels=%s", message_id, have)
    return ok
