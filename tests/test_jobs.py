"""가짜 Gmail로 발송·분할·라벨·재시도·중복 방지·삭제 흐름을 검증한다."""

from __future__ import annotations

import itertools
import json
from email import message_from_bytes, policy
from pathlib import Path

import pytest

from meetrec import jobs, mailer, prefs, proc
from meetrec.config import load_config


class _Req:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class FakeGmail:
    def __init__(self):
        self.labels_by_name: dict[str, str] = {"INBOX": "INBOX", "SENT": "SENT"}
        self.store: dict[str, dict] = {}
        self.send_calls = 0
        self.fail_on_send_call: set[int] = set()
        self._ids = itertools.count(1)

    # service.users()
    def users(self):
        return self

    def getProfile(self, userId):
        return _Req(lambda: {"emailAddress": "me@pickycorp.com"})

    # service.users().labels()
    def labels(self):
        outer = self

        class L:
            def list(self, userId):
                return _Req(lambda: {"labels": [{"name": n, "id": i} for n, i in outer.labels_by_name.items()]})

            def create(self, userId, body):
                def go():
                    lid = f"Label_{next(outer._ids)}"
                    outer.labels_by_name[body["name"]] = lid
                    return {"id": lid, "name": body["name"]}

                return _Req(go)

        return L()

    # service.users().messages()
    def messages(self):
        outer = self

        class M:
            def send(self, userId, body, media_body):
                def go():
                    outer.send_calls += 1
                    if outer.send_calls in outer.fail_on_send_call:
                        raise ConnectionError("네트워크 끊김(테스트)")
                    raw = media_body.getbytes(0, media_body.size())
                    mid = f"msg{next(outer._ids)}"
                    parsed = message_from_bytes(raw, policy=policy.default)
                    outer.store[mid] = {
                        "labels": {"SENT", "INBOX"},
                        "subject": parsed["Subject"],
                        "to": parsed["To"],
                        "body": parsed.get_body(("plain",)).get_content(),
                        "attachments": [(p.get_filename(), len(p.get_payload(decode=True))) for p in parsed.iter_attachments()],
                        "headers": {k: str(v) for k, v in parsed.items()},
                    }
                    return {"id": mid}

                return _Req(go)

            def list(self, userId, q, maxResults):
                token = q.split('"')[1]
                names = {i: n for n, i in outer.labels_by_name.items()}
                skip = {w[len("-label:"):] for w in q.split() if w.startswith("-label:")}

                def ok(v):
                    have = {names.get(i, i) for i in v["labels"]}
                    return token in v["body"] and not ("-in:sent" in q and "SENT" in v["labels"]) and not have & skip

                return _Req(lambda: {"messages": [{"id": k} for k, v in outer.store.items() if ok(v)]})

            def modify(self, userId, id, body):
                return _Req(lambda: outer.store[id]["labels"].update(body["addLabelIds"]))

            def get(self, userId, id, format, metadataHeaders=()):
                def go():
                    m = outer.store[id]
                    hs = [{"name": k, "value": v} for k, v in m.get("headers", {}).items() if k in metadataHeaders]
                    return {"id": id, "labelIds": sorted(m["labels"]), "payload": {"headers": hs}}

                return _Req(go)

        return M()


@pytest.fixture
def env(tmp_path, monkeypatch):
    fake = FakeGmail()
    monkeypatch.setattr(jobs, "JOBS_DIR", tmp_path / "jobs")
    monkeypatch.setattr(jobs, "HISTORY_PATH", tmp_path / "history.jsonl")
    monkeypatch.setattr(jobs, "LEARNED_LABELS_PATH", tmp_path / "label_names.json")
    monkeypatch.setattr(jobs, "get_credentials", lambda interactive=False: object())
    monkeypatch.setattr(jobs, "gmail_service", lambda creds: fake)
    monkeypatch.setattr(jobs, "notify", lambda *a, **k: None)
    monkeypatch.setattr(prefs, "PREFS_PATH", tmp_path / "console.json")
    cfg = load_config(tmp_path / "none.yaml")
    cfg["domain_labels"] = {"abcbeauty.co.kr": "ABC뷰티"}
    cfg["audio"]["keep"] = True  # 아래 기존 테스트는 녹음 파일도 보내는 경우 (기본은 전사문만: 맨 아래 테스트)
    cfg["mail"]["max_attachment_mb"] = 1  # 10분 오디오(약 2.4MB) → 3조각
    cfg["delivery"] = "gmail"
    cfg["output_dir"] = str(tmp_path / "out")
    cfg["transcript_archive_dir"] = str(tmp_path / "archive")
    monkeypatch.setattr(jobs, "load_config", lambda: cfg)
    return fake, cfg, tmp_path


def _transcribed_job(tmp_path) -> jobs.Job:
    jobs.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job = jobs.Job.create()
    import numpy as np

    rng = np.random.default_rng(0)
    pcm = job.dir / "src.pcm"
    (np.clip(rng.normal(0, 0.12, 600 * 48000), -1, 1) * 32767).astype("<i2").tofile(pcm)
    from meetrec import audio

    audio.pcm_to_m4a(pcm, 48000, job.file(jobs.M4A), "32k", normalize=False)
    pcm.unlink()
    job.file(jobs.SEGMENTS).write_text(
        json.dumps([{"start": 1.0, "end": 3.0, "text": "안녕하세요 GMV 리뷰하겠습니다"}], ensure_ascii=False),
        encoding="utf-8",
    )
    job.data["meeting"] = {
        "source": "calendar", "title": "ABC뷰티 주간 싱크",
        "start": "2026-11-17T14:00:00+09:00", "end": "2026-11-17T15:00:00+09:00",
        "attendees": [{"email": "me@pickycorp.com"}, {"email": "lee@abcbeauty.co.kr", "name": "이대리"}],
        "organizer": {"email": "me@pickycorp.com"}, "location": "", "conference": "", "html_link": "",
    }
    job.data["recording"].update(started_at="2026-11-17T14:02:00+09:00", ended_at="2026-11-17T14:12:00+09:00", duration_sec=600)
    job.set_status("transcribed")
    return job


def _summary_job(tmp_path, text: str = "회의에서 다음 출시 일정과 담당 작업을 확인했습니다. " * 8) -> jobs.Job:
    jobs.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job = jobs.Job.create()
    job.file(jobs.SEGMENTS).write_text(
        json.dumps([{"start": 1.0, "end": 3.0, "text": text}], ensure_ascii=False), encoding="utf-8"
    )
    job.data["meeting"] = {"source": "manual", "title": "샘플 주간 회의", "attendees": []}
    job.data["recording"].update(
        started_at="2026-11-17T14:02:00+09:00", ended_at="2026-11-17T14:12:00+09:00", duration_sec=600,
    )
    job.set_status("transcribed")
    return job


def _summary_result():
    return {
        "ko": {"decisions": ["금요일 출시를 결정함"], "actions": ["담당자: 문서 정리"], "points": ["일정 검토"]},
        "en": {"decisions": ["Friday launch was decided"], "actions": ["Owner: organize docs"],
               "points": ["Schedule review"]},
        "engine": "claude:sonnet", "cost_usd": 0.02, "sec": 0.5,
    }


def test_summary_is_written_before_transcript_and_mail(env, monkeypatch):
    fake, cfg, tmp = env
    cfg["audio"]["keep"] = False
    cfg["transcript_archive"] = False
    cfg["mail"]["max_attachment_mb"] = 18
    prefs.set_summary_engine("claude:sonnet")
    calls = []

    def summarize(*args, **kwargs):
        calls.append((args, kwargs))
        return _summary_result()

    monkeypatch.setattr(jobs.summary, "summarize", summarize)
    job = _summary_job(tmp)
    worker = jobs.Worker(on_change=lambda: None)
    worker._deliver(job, cfg)

    assert len(calls) == 1 and job.data["summary"]["engine"] == "claude:sonnet"
    transcript = job.file(jobs.TRANSCRIPT).read_text(encoding="utf-8")
    assert transcript.index("미팅명:") < transcript.index("요약\n") < transcript.index("─" * 40)
    assert transcript.index("─" * 40) < transcript.index("[00:00:01]")
    (message,) = fake.store.values()
    assert message["body"].index("미팅명:") < message["body"].index("요약")
    assert message["body"].index("요약") < message["body"].index("──────────── 전사문")


def test_summary_off_keeps_transcript_format_byte_identical(env, monkeypatch):
    _fake, _cfg, tmp = env
    prefs.set_summary_engine("off")
    monkeypatch.setattr(jobs.summary, "summarize", lambda *_args, **_kwargs: pytest.fail("요약을 호출하면 안 됨"))
    job = _summary_job(tmp)
    worker = jobs.Worker(on_change=lambda: None)

    worker._summarize(job, _cfg)
    transcript_text = worker._write_transcript(job)
    header = mailer.meeting_info_text(job.data, [])

    assert job.file(jobs.TRANSCRIPT).read_text(encoding="utf-8") == (
        f"{header}\n\n{'─' * 40}\n\n{transcript_text}\n"
    )
    assert "summary" not in job.data


def test_short_transcript_skips_summary(env, monkeypatch):
    _fake, cfg, tmp = env
    prefs.set_summary_engine("claude:haiku")
    monkeypatch.setattr(jobs.summary, "summarize", lambda *_args, **_kwargs: pytest.fail("요약을 호출하면 안 됨"))
    job = _summary_job(tmp, "짧은 회의")

    jobs.Worker(on_change=lambda: None)._summarize(job, cfg)

    assert job.data["summary"] == {"skipped": "short"}


def test_summary_failure_twice_does_not_block_delivery(env, monkeypatch):
    fake, cfg, tmp = env
    cfg["audio"]["keep"] = False
    cfg["transcript_archive"] = False
    cfg["mail"]["max_attachment_mb"] = 18
    prefs.set_summary_engine("claude:fable")

    def fail(*_args, **_kwargs):
        raise RuntimeError("fake summary failure")

    monkeypatch.setattr(jobs.summary, "summarize", fail)
    job = _summary_job(tmp)
    worker = jobs.Worker(on_change=lambda: None)
    worker._summarize(job, cfg)
    worker._deliver(job, cfg)

    assert job.data["summary_attempts"] == 2
    assert job.data["summary"] == {"error": "fake summary failure"}
    assert job.status == "sent" and fake.send_calls == 1


def test_summary_cancelled_propagates(env, monkeypatch):
    _fake, cfg, tmp = env
    prefs.set_summary_engine("claude:sonnet")

    def cancel(*_args, **_kwargs):
        raise proc.Cancelled("paused")

    monkeypatch.setattr(jobs.summary, "summarize", cancel)
    job = _summary_job(tmp)

    with pytest.raises(proc.Cancelled):
        jobs.Worker(on_change=lambda: None)._summarize(job, cfg)
    assert "summary_attempts" not in job.data and "summary" not in job.data


def test_send_split_label_verify_cleanup(env):
    fake, cfg, tmp = env
    job = _transcribed_job(tmp)
    w = jobs.Worker(on_change=lambda: None)
    w._process(jobs.Job.load(job.dir))

    assert not job.dir.exists(), "발송 확인 후 작업 폴더가 지워져야 함"
    assert len(fake.store) == 3 and fake.send_calls == 3
    root = fake.labels_by_name["미팅녹취"]
    assert not [n for n in fake.labels_by_name if n.startswith("미팅녹취/")], "기본은 '미팅녹취' 라벨 하나만"
    subjects = sorted(m["subject"] for m in fake.store.values())
    assert subjects == [f"[미팅녹취] ABC뷰티 주간 싱크 | 2026-11-17 ({i}/3)" for i in (1, 2, 3)]
    for m in fake.store.values():
        assert {root, "SENT"} <= m["labels"]
        assert sum(size for _, size in m["attachments"]) <= 1_000_000
    first = next(m for m in fake.store.values() if m["subject"].endswith("(1/3)"))
    assert [n for n, _ in first["attachments"]] == [
        "2026-11-17_ABC뷰티_주간_싱크_1of3.m4a",
        "2026-11-17_ABC뷰티_주간_싱크_전사문.txt",
    ]
    assert "안녕하세요 GMV 리뷰하겠습니다" in first["body"]
    hist = [json.loads(line) for line in (tmp / "history.jsonl").read_text(encoding="utf-8").splitlines()]
    assert hist[0]["labels"] == ["미팅녹취"] and len(hist[0]["message_ids"]) == 3


def test_failure_keeps_files_and_retry_does_not_duplicate(env):
    fake, cfg, tmp = env
    fake.fail_on_send_call = {2}  # 두 번째 메일 발송 중 실패
    job = _transcribed_job(tmp)
    w = jobs.Worker(on_change=lambda: None)
    w._process(jobs.Job.load(job.dir))

    j = jobs.Job.load(job.dir)
    assert j is not None and j.status == "transcribed", "실패하면 파일과 상태가 남아야 함"
    assert j.file(jobs.M4A).exists()
    assert j.data["attempts"] == 1 and j.data["next_retry_at"] and "네트워크" in j.data["last_error"]
    assert [k for k, v in j.data["sent"].items() if v.get("message_id")] == ["1"] and len(fake.store) == 1
    assert w._next_job() is None, "재시도 시각 전에는 다시 처리하지 않음"

    w.retry_all_now()
    j = w._next_job()
    w._process(j)
    assert not job.dir.exists()
    assert len(fake.store) == 3, "이미 보낸 1번 메일은 다시 보내지 않음"


def test_crash_after_send_is_detected(env):
    """메일은 나갔지만 message_id 저장 전에 앱이 꺼진 경우 → 본문 토큰으로 찾아 재발송하지 않음."""
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    job = _transcribed_job(tmp)
    w = jobs.Worker(on_change=lambda: None)
    w._process(jobs.Job.load(job.dir))
    assert len(fake.store) == 1

    job2 = _transcribed_job(tmp)
    # job2가 job과 같은 토큰을 갖도록 id를 맞추고, 이전 시도가 있었던 것처럼 만든다
    fake.store["msg_prev"] = {"labels": {"SENT"}, "subject": "", "body": f"... MRJOB {job2.id} 1of1 ...", "attachments": []}
    job2.data["attempts"] = 1
    job2.save()
    before = fake.send_calls
    w._process(jobs.Job.load(job2.dir))
    assert fake.send_calls == before, "이미 보낸 메일을 찾아서 재발송하지 않아야 함"
    assert not job2.dir.exists()


def test_recover_interrupted_recording(env, tmp_path):
    jobs.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job = jobs.Job.create()
    job.file(jobs.PCM).write_bytes(b"\x00\x01" * 48000 * 5)  # 5초
    empty = jobs.Job.create()
    assert jobs.recover_interrupted() == 1
    j = jobs.Job.load(job.dir)
    assert j.status == "recorded" and j.data["recording"]["duration_sec"] == pytest.approx(5)
    assert j.data["meeting"]["source"] == "manual" and "복구됨" in j.title
    assert not empty.dir.exists()


def test_recipients_chosen_per_recording(env):
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    job = _transcribed_job(tmp)
    job.data["recipients"] = ["me@pickycorp.com", "team@pickycorp.com"]
    job.save()
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    (msg,) = fake.store.values()
    assert msg["to"] == "me@pickycorp.com, team@pickycorp.com"
    hist = json.loads((tmp / "history.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert hist["recipients"] == ["me@pickycorp.com", "team@pickycorp.com"]



def test_group_recipient_expands_to_members(env):
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    prefs.set_group("#team-room", ["a@example.com", "me@pickycorp.com"])
    job = _transcribed_job(tmp)
    job.data["recipients"] = ["me@pickycorp.com", "#team-room"]
    job.save()
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    (msg,) = fake.store.values()
    assert msg["to"] == "me@pickycorp.com, a@example.com"
    # 내 메일함엔 '미팅녹취/그룹' 라벨도, 받는 쪽 앱이 알아보도록 그룹 표시 헤더도
    assert {fake.labels_by_name["미팅녹취"], fake.labels_by_name["미팅녹취/team-room"]} <= msg["labels"]
    assert msg["headers"][mailer.GROUP_HEADER] == "team-room"
    hist = json.loads((tmp / "history.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert hist["recipients"] == ["me@pickycorp.com", "a@example.com"]

def test_default_recipient_is_account(env):
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    (msg,) = fake.store.values()
    assert msg["to"] == "me@pickycorp.com"


def test_console_meeting_labels_and_mail(env):
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    from meetrec.gcal import console_meeting

    cfg["labels"]["per_client"] = True  # 하위 라벨을 켠 경우
    job = _transcribed_job(tmp)
    job.data["meeting"] = console_meeting("ACME 광고 미팅", ["a@acme-korea.com", "me@pickycorp.com"], "abc123")
    job.save()
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    (msg,) = fake.store.values()
    assert "미팅녹취/ACME" in fake.labels_by_name
    assert "콘솔에서 만든 미팅" in msg["body"]


def test_short_recording_deleted_without_mail_or_history(env):
    fake, cfg, tmp = env
    jobs.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job = jobs.Job.create()
    job.file(jobs.PCM).write_bytes(b"\x00\x00" * 48000 * 20)  # 20초
    job.data["meeting"] = {"source": "manual", "title": "짧은 테스트", "attendees": []}
    job.data["recording"].update(started_at="2026-11-19T10:00:00+09:00", samplerate=48000, duration_sec=20)
    job.set_status("recorded")
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert not job.dir.exists() and fake.send_calls == 0
    assert not (tmp / "history.jsonl").exists()


def test_retries_stop_after_limit_and_resume_on_request(env):
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    cfg["retry_delays_sec"] = [60, 300, 900]
    fake.fail_on_send_call = set(range(1, 100))  # 네트워크가 계속 안 되는 상황
    job = _transcribed_job(tmp)
    w = jobs.Worker(on_change=lambda: None)
    for _ in range(4):  # 첫 시도 + 자동 재시도 3번
        j = jobs.Job.load(job.dir)
        j.data["next_retry_at"] = None  # 재시도 시각이 된 것처럼
        j.save()
        w._process(jobs.Job.load(job.dir))
    j = jobs.Job.load(job.dir)
    assert j.data["gave_up"] and j.data["next_retry_at"] is None and j.data["auto_retries"] == 4
    assert w._next_job() is None, "자동 재시도를 다 쓰면 더 시도하지 않음"
    assert j.file(jobs.M4A).exists(), "파일은 그대로 보관"
    w.retry_all_now()  # 앱을 다시 열었을 때
    j = jobs.Job.load(job.dir)
    assert not j.data["gave_up"] and j.data["auto_retries"] == 0 and j.data["attempts"] == 4
    assert w._next_job() is not None


def test_paused_worker_does_nothing(env):
    fake, cfg, tmp = env
    cfg["mail"]["max_attachment_mb"] = 18
    job = _transcribed_job(tmp)
    w = jobs.Worker(on_change=lambda: None)
    w.pause("노트북을 닫음")
    w._process(jobs.Job.load(job.dir))
    assert fake.send_calls == 0 and jobs.Job.load(job.dir).status == "transcribed"
    assert w.summary()["paused"] == "노트북을 닫음"
    w.resume()
    w._process(jobs.Job.load(job.dir))
    assert not job.dir.exists() and fake.send_calls == 1


def test_pause_stops_running_subprocess():
    import threading
    import time

    from meetrec import proc

    result = {}

    def long_task():
        try:
            proc.run(["sleep", "30"])
            result["done"] = True
        except proc.Cancelled:
            result["cancelled"] = True

    t = threading.Thread(target=long_task)
    t.start()
    time.sleep(0.3)
    start = time.time()
    assert proc.cancel_all() == 1
    t.join(timeout=5)
    assert result == {"cancelled": True} and time.time() - start < 3


def test_folder_delivery_without_google(env):
    fake, cfg, tmp = env
    cfg["delivery"] = "folder"
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert fake.send_calls == 0 and not job.dir.exists()
    (folder,) = (tmp / "out").iterdir()
    assert folder.name == "2026-11-17 1402 ABC뷰티 주간 싱크"
    names = sorted(p.name for p in folder.iterdir() if not p.name.startswith("."))
    assert names == ["2026-11-17 ABC뷰티 주간 싱크 전사문.txt", "2026-11-17 ABC뷰티 주간 싱크.m4a"]
    txt = (folder / names[0]).read_text(encoding="utf-8")
    assert "미팅명: ABC뷰티 주간 싱크" in txt and "안녕하세요 GMV 리뷰하겠습니다" in txt
    hist = json.loads((tmp / "history.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert hist["folder"] == str(folder) and hist["message_ids"] == []


def test_both_delivery_saves_and_sends(env):
    fake, cfg, tmp = env
    cfg["delivery"] = "both"
    cfg["mail"]["max_attachment_mb"] = 18
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert fake.send_calls == 1 and len(list((tmp / "out").iterdir())) == 1


# ---- 전사문 보관 (받는 곳과 상관없이 맥에 모아 두기)
def test_transcript_archived_even_with_gmail_only(env):
    fake, cfg, tmp = env
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert fake.send_calls == 3 and not job.dir.exists(), "Gmail 발송 뒤 작업 폴더는 지워져도"
    (saved,) = (tmp / "archive").iterdir()
    assert saved.name == "2026-11-17 1402 ABC뷰티 주간 싱크.txt", "전사문은 보관 폴더에 남는다"
    txt = saved.read_text(encoding="utf-8")
    assert "미팅명: ABC뷰티 주간 싱크" in txt and "안녕하세요 GMV 리뷰하겠습니다" in txt
    hist = json.loads((tmp / "history.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert hist["transcript"] == str(saved)
    assert not (tmp / "out").exists(), "Gmail로만 받으면 결과 폴더(녹음 파일)는 만들지 않음"


def test_live_translation_is_archived_but_not_copied_to_delivery_folder(env):
    fake, cfg, tmp = env
    cfg["delivery"] = "folder"
    cfg["audio"]["keep"] = False
    jobs.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job = jobs.Job.create()
    job.data["meeting"] = {
        "source": "manual", "title": "실시간 회의", "attendees": [],
    }
    job.data["recording"].update(
        started_at="2026-11-17T14:02:00+09:00",
        ended_at="2026-11-17T14:12:00+09:00", duration_sec=600,
    )
    job.file(jobs.SEGMENTS).write_text(
        json.dumps([{"start": 1.0, "end": 2.0, "text": "안녕하세요"}], ensure_ascii=False),
        encoding="utf-8",
    )
    (job.dir / "live.jsonl").write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in [
            {"type": "sentence", "id": 1, "t0": 1.0, "text": "안녕하세요"},
            {"type": "translation", "id": 1, "text": "Hello", "failed": False},
        ]) + "\n",
        encoding="utf-8",
    )
    job.set_status("transcribed")

    jobs.Worker(on_change=lambda: None)._deliver(job, cfg)

    archived = Path(job.data["archived_live"])
    assert archived.name == "2026-11-17 1402 실시간 회의 실시간 번역.txt"
    assert "[00:00:01] 안녕하세요\n    → Hello" in archived.read_text(encoding="utf-8")
    folder = Path(job.data["saved_folder"])
    assert len([path for path in folder.iterdir() if not path.name.startswith(".")]) == 1
    assert not list(folder.glob("*실시간 번역*"))


def test_transcript_archived_before_mail_and_not_duplicated_on_retry(env):
    fake, cfg, tmp = env
    fake.fail_on_send_call = {1}  # 첫 메일부터 실패 (인터넷 끊김)
    job = _transcribed_job(tmp)
    w = jobs.Worker(on_change=lambda: None)
    w._process(jobs.Job.load(job.dir))
    assert len(list((tmp / "archive").iterdir())) == 1, "메일이 실패해도 전사문은 이미 보관됨"
    w.retry_all_now()
    w._process(w._next_job())
    assert not job.dir.exists()
    assert [p.name for p in (tmp / "archive").iterdir()] == ["2026-11-17 1402 ABC뷰티 주간 싱크.txt"]


def test_transcript_archive_in_folder_mode_and_name_collision(env):
    fake, cfg, tmp = env
    cfg["delivery"] = "folder"
    (tmp / "archive").mkdir()
    (tmp / "archive" / "2026-11-17 1402 ABC뷰티 주간 싱크.txt").write_text("다른 미팅", encoding="utf-8")
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    names = sorted(p.name for p in (tmp / "archive").iterdir())
    assert names == ["2026-11-17 1402 ABC뷰티 주간 싱크 (2).txt", "2026-11-17 1402 ABC뷰티 주간 싱크.txt"]
    assert len(list((tmp / "out").iterdir())) == 1, "폴더 저장도 그대로"


def test_transcript_archive_can_be_turned_off(env):
    fake, cfg, tmp = env
    cfg["transcript_archive"] = False
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert not (tmp / "archive").exists()


def test_archive_dir_default_and_console_can_open_it(tmp_path):
    from meetrec import output

    cfg = {"output_dir": str(tmp_path / "out")}
    assert output.archive_dir(cfg) == tmp_path / "out" / "전사문"
    cfg["transcript_archive_dir"] = str(tmp_path / "elsewhere")
    assert output.is_inside_output(str(tmp_path / "elsewhere" / "a.txt"), cfg)
    assert output.is_inside_output(str(tmp_path / "out" / "x"), cfg)
    assert not output.is_inside_output("/etc/hosts", cfg)


def test_archive_failure_does_not_block_mail(env, monkeypatch):
    fake, cfg, tmp = env
    from meetrec import output

    def denied(*a, **k):
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(output, "archive_transcript", denied)
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert fake.send_calls == 3 and not job.dir.exists(), "보관을 못 해도 메일은 보낸다"


# ---- 기본: 녹음 파일 없이 전사문만, 외부 미팅은 팀 계정에도


def _transcript_only(cfg):
    cfg["audio"]["keep"] = False
    cfg["mail"]["max_attachment_mb"] = 18


def test_transcript_only_mail_by_default(env):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))

    assert len(fake.store) == 1 and not job.dir.exists()
    m = next(iter(fake.store.values()))
    assert m["subject"] == "[미팅녹취] ABC뷰티 주간 싱크 | 2026-11-17", "제목 형식은 그대로"
    assert [n for n, _ in m["attachments"]] == ["2026-11-17_ABC뷰티_주간_싱크_전사문.txt"], "녹음 파일은 첨부하지 않음"
    assert "안녕하세요 GMV 리뷰하겠습니다" in m["body"]


def test_compress_and_transcribe_delete_audio(env, monkeypatch):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    import numpy as np

    jobs.JOBS_DIR.mkdir(parents=True, exist_ok=True)
    job = jobs.Job.create()
    (np.zeros(40 * 48000) + 0.01 * 32767).astype("<i2").tofile(job.file(jobs.PCM))
    job.data["recording"].update(samplerate=48000, started_at="2026-11-17T14:02:00+09:00")
    job.set_status("recorded")
    monkeypatch.setattr(jobs.transcribe, "run_whisper",
                        lambda src, cfg, title: ([{"start": 0.0, "end": 1.0, "text": "테스트"}], {"language": "ko"}))
    w = jobs.Worker(on_change=lambda: None)
    assert w._compress(job, cfg)
    assert not job.file(jobs.M4A).exists(), "보낼 녹음 파일을 만들지 않음"
    w._transcribe(job, cfg)
    assert job.status == "transcribed" and job.file(jobs.SEGMENTS).exists()
    assert not any(job.file(n).exists() for n in (jobs.PCM, jobs.WAV16K, jobs.M4A)), "전사가 끝나면 녹음 파일은 지움"


def test_folder_keeps_only_transcript_by_default(env):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    cfg["delivery"] = "folder"
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    folder = next((tmp / "out").iterdir())
    assert sorted(p.name for p in folder.iterdir() if not p.name.startswith(".")) == [
        "2026-11-17 ABC뷰티 주간 싱크 전사문.txt"
    ]


def _sent_to(fake) -> list[str]:
    return [a.strip() for m in fake.store.values() for a in m["to"].split(",")]


def test_external_meeting_also_goes_to_team(env):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    prefs.set_team_email("team@example.com")
    job = _transcribed_job(tmp)  # 참석자에 외부 도메인(abcbeauty.co.kr)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert _sent_to(fake) == ["me@pickycorp.com", "team@example.com"]
    hist = json.loads((tmp / "history.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert hist["team_email"] == "team@example.com" and "team@example.com" in hist["recipients"]


@pytest.mark.parametrize("attendees, source", [
    ([{"email": "me@pickycorp.com"}, {"email": "kim@pickycorp.com"}], "calendar"),  # 내부 미팅
    ([], "manual"),  # 캘린더에 없는 미팅
])
def test_internal_or_unscheduled_meeting_goes_only_to_default(env, attendees, source):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    prefs.set_team_email("team@example.com")
    job = _transcribed_job(tmp)
    job.data["meeting"].update(attendees=attendees, source=source)
    job.save()
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert _sent_to(fake) == ["me@pickycorp.com"]


@pytest.mark.parametrize("enabled, choice, expect_team", [
    (True, None, True),     # 기본: 외부 미팅은 팀 계정에도
    (False, None, False),   # 설정에서 끔
    (True, False, False),   # 이번 미팅만 뺌
    (False, True, True),    # 설정은 꺼도 이번 미팅만 보냄
])
def test_team_mail_is_default_but_optional(env, enabled, choice, expect_team):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    prefs.set_team_email("team@example.com")
    prefs.set_team_enabled(enabled)
    job = _transcribed_job(tmp)
    if choice is not None:
        job.data["send_team"] = choice
        job.save()
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert ("team@example.com" in _sent_to(fake)) is expect_team


def test_no_team_address_means_no_team_mail(env):
    fake, cfg, tmp = env
    _transcript_only(cfg)
    job = _transcribed_job(tmp)
    jobs.Worker(on_change=lambda: None)._process(jobs.Job.load(job.dir))
    assert _sent_to(fake) == ["me@pickycorp.com"]


def test_received_transcripts_get_labels():
    """팀원 앱이 보낸 전사문(받은 메일)에 '미팅녹취'와 '미팅녹취/그룹' 라벨을 붙인다. 한 번만."""
    fake = FakeGmail()
    fake.store["r1"] = {"labels": {"INBOX"}, "body": "전사문… (MRJOB 1 1of1)", "headers": {mailer.GROUP_HEADER: "team-room"}}
    fake.store["r2"] = {"labels": {"INBOX"}, "body": "전사문… (MRJOB 2 1of1)", "headers": {}}
    fake.store["r3"] = {"labels": {"INBOX"}, "body": "다른 메일", "headers": {}}
    fake.store["s1"] = {"labels": {"SENT", "INBOX"}, "body": "내가 보낸 것 (MRJOB 3 1of1)", "headers": {}}
    assert mailer.label_received(fake, "미팅녹취") == 2
    root, grp = fake.labels_by_name["미팅녹취"], fake.labels_by_name["미팅녹취/team-room"]
    assert {root, grp} <= fake.store["r1"]["labels"]
    assert root in fake.store["r2"]["labels"] and grp not in fake.store["r2"]["labels"]
    assert fake.store["r3"]["labels"] == {"INBOX"} and fake.store["s1"]["labels"] == {"SENT", "INBOX"}
    assert mailer.label_received(fake, "미팅녹취") == 0  # 이미 붙인 메일은 다시 보지 않음


def test_worker_labels_inbox_when_idle_and_throttles(env, monkeypatch):
    fake, cfg, tmp = env
    calls = []
    monkeypatch.setattr(jobs.mailer, "label_received", lambda svc, root: calls.append(root) or 0)
    w = jobs.Worker(on_change=lambda: None)
    w._label_inbox()
    w._label_inbox()  # 10분 안에는 다시 안 함
    assert calls == ["미팅녹취"]
    cfg["delivery"] = "folder"  # Gmail을 안 쓰면 건드리지 않음
    w2 = jobs.Worker(on_change=lambda: None)
    w2._label_inbox()
    assert calls == ["미팅녹취"]
