"""녹음 한 건 = 작업(Job) 하나. 단계별 상태를 job.json에 저장하고 백그라운드에서 처리·재시도한다.

상태 흐름:
  recording → (awaiting_meeting) → recorded → compressed → transcribed → sent → (폴더 삭제)

- 각 단계는 끝날 때마다 상태를 저장하므로, 실패하거나 앱이 꺼져도 그 단계부터 다시 시작한다.
- 메일은 나눈 조각마다 message_id를 저장해 두어 재시도해도 중복 발송하지 않는다.
- 로컬 파일은 모든 메일의 발송·라벨을 Gmail에서 다시 조회해 확인한 뒤에만 지운다.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from . import audio, claudecli, i18n, labels, mailer, output, prefs, proc, summary, terms, transcribe
from .config import DATA_DIR, HISTORY_PATH, JOBS_DIR, LEARNED_LABELS_PATH, load_config
from .gcal import manual_meeting
from .google_auth import AuthRequired, get_credentials, gmail_service
from .notify import notify
from .osutil import IS_WINDOWS

log = logging.getLogger(__name__)

PCM = "recording.pcm"
WAV16K = "whisper16k.wav"
M4A = "audio.m4a"
SEGMENTS = "segments.json"
TRANSCRIPT = "transcript.txt"

PROCESSABLE = ("recorded", "compressed", "transcribed", "sent")
INBOX_LABEL_EVERY_SEC = 600  # 팀원이 보낸 전사문에 라벨 붙이기 (Gmail 연결 시)
STEP_LABEL = {
    "recorded": "준비 중",  # i18n: keep
    "compressed": "전사 중",  # i18n: keep
    "transcribed": "저장·발송 중",  # i18n: keep
    "sent": "정리 중",  # i18n: keep
}
STEP_LABEL_EN = {
    "recorded": "Preparing",
    "compressed": "Transcribing",
    "transcribed": "Saving and sending",
    "sent": "Cleaning up",
}


def step_label(status: str) -> str:
    return i18n.t(STEP_LABEL.get(status, status), STEP_LABEL_EN.get(status, status))


def keep_audio(cfg: dict) -> bool:
    """녹음 파일도 보낼지. 기본은 전사문만 보내고 녹음 파일은 전사가 끝나면 지운다."""
    return bool((cfg.get("audio") or {}).get("keep", False))


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


class Job:
    def __init__(self, path: Path, data: dict):
        self.dir = path
        self.data = data

    # 편의 접근자
    @property
    def id(self) -> str:
        return self.data["id"]

    @property
    def status(self) -> str:
        return self.data["status"]

    @property
    def title(self) -> str:
        m = self.data.get("meeting") or {}
        return m.get("title") or i18n.t("(미팅명 미정)", "(Meeting title not set)")

    def file(self, name: str) -> Path:
        return self.dir / name

    def save(self) -> None:
        tmp = self.dir / "job.json.tmp"
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.dir / "job.json")

    def set_status(self, status: str) -> None:
        self.data["status"] = status
        self.data["updated_at"] = _now_iso()
        self.save()

    def delete(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)

    @classmethod
    def create(cls) -> "Job":
        JOBS_DIR.mkdir(parents=True, exist_ok=True)
        base = datetime.now().strftime("%Y%m%d-%H%M%S")
        job_id, n = base, 1
        while (JOBS_DIR / job_id).exists():
            n += 1
            job_id = f"{base}-{n}"
        d = JOBS_DIR / job_id
        d.mkdir(parents=True)
        job = cls(
            d,
            {
                "id": job_id,
                "status": "recording",
                "created_at": _now_iso(),
                "updated_at": _now_iso(),
                "meeting": None,
                "recording": {"started_at": _now_iso(), "ended_at": None, "duration_sec": 0, "samplerate": 48000},
                "parts": [],
                "sent": {},
                "label_names": [],
                "attempts": 0,
                "next_retry_at": None,
                "last_error": None,
            },
        )
        job.save()
        return job

    @classmethod
    def load(cls, d: Path) -> "Job | None":
        try:
            return cls(d, json.loads((d / "job.json").read_text(encoding="utf-8")))
        except FileNotFoundError:
            return None  # 발송 확인 후 지워지는 중인 작업 (콘솔이 목록을 읽는 순간과 겹칠 수 있음)
        except Exception:
            log.exception("job.json 읽기 실패: %s", d)
            return None


def all_jobs() -> list[Job]:
    if not JOBS_DIR.exists():
        return []
    jobs = [Job.load(d) for d in sorted(JOBS_DIR.iterdir()) if d.is_dir()]
    return [j for j in jobs if j is not None]


def recover_interrupted() -> int:
    """앱이 녹음 중에 꺼졌던 작업을 처리 대기 상태로 되살린다. 앱 시작 직후에만 호출."""
    n = 0
    for job in all_jobs():
        if job.status not in ("recording", "awaiting_meeting"):
            continue
        pcm = job.file(PCM)
        if not pcm.exists() or pcm.stat().st_size == 0:
            log.info("빈 녹음 작업 삭제: %s", job.id)
            job.delete()
            continue
        rec = job.data["recording"]
        rec["duration_sec"] = pcm.stat().st_size / 2 / rec.get("samplerate", 48000)
        rec["ended_at"] = datetime.fromtimestamp(pcm.stat().st_mtime).astimezone().isoformat(timespec="seconds")
        if not job.data.get("meeting"):
            started = datetime.fromisoformat(rec["started_at"])
            job.data["meeting"] = manual_meeting(i18n.t(f"미팅 {started:%H:%M} (복구됨)",
                                                         f"Meeting {started:%H:%M} (recovered)"))
        job.set_status("recorded")
        n += 1
        log.info("중단된 녹음 복구: %s", job.id)
    return n


class Worker(threading.Thread):
    def __init__(self, on_change: Callable[[], None]):
        super().__init__(name="job-worker", daemon=True)
        self.on_change = on_change
        self._wake = threading.Event()
        self._stop_event = threading.Event()
        self.current: tuple[str, str] | None = None  # (미팅명, 단계)
        self.current_id: str | None = None
        self._auth_notified = False
        self.model_download = None  # app이 넣어 준다 (처음 실행 때 모델 내려받기)
        self._paused = threading.Event()  # 설정돼 있으면 처리를 멈춘다 (노트북을 닫았을 때)
        self.pause_reason = ""
        self._inbox_at = 0.0  # 받은 전사문 라벨 정리를 마지막으로 한 때 (monotonic)

    # ---- 외부에서 호출 ----
    def wake(self) -> None:
        self._wake.set()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake.set()

    def pause(self, reason: str) -> None:
        """처리를 멈춘다. 진행 중인 압축·전사 프로세스도 바로 끝낸다 (작업은 그 단계부터 다시 하면 됨)."""
        self._paused.set()
        self.pause_reason = reason
        n = proc.cancel_all()
        log.info("처리 일시 정지: %s%s", reason, f" (진행 중이던 작업 {n}개 중단)" if n else "")
        self._changed()

    def resume(self) -> bool:
        """멈춘 처리를 다시 시작한다. 실제로 멈춰 있었으면 True."""
        was = self._paused.is_set()
        self._paused.clear()
        self.pause_reason = ""
        if was:
            log.info("처리 다시 시작")
        self.wake()
        return was

    @property
    def paused(self) -> bool:
        return self._paused.is_set()

    def retry_all_now(self) -> None:
        """사람이 다시 시도를 눌렀을 때: 대기·포기한 작업을 바로 다시 처리하고 자동 재시도 횟수를 새로 센다."""
        for job in all_jobs():
            if job.status in PROCESSABLE and (
                job.data.get("next_retry_at") or job.data.get("gave_up") or job.data.get("auto_retries")
            ):
                job.data["next_retry_at"] = None
                job.data["gave_up"] = False
                job.data["auto_retries"] = 0
                job.save()
        self._auth_notified = False
        self.resume()

    def summary(self) -> dict:
        pending, failing = 0, 0
        gave_up = 0
        for job in all_jobs():
            if job.status in PROCESSABLE or job.status == "awaiting_meeting":
                pending += 1
                if job.data.get("last_error"):
                    failing += 1
                if job.data.get("gave_up"):
                    gave_up += 1
        return {"pending": pending, "failing": failing, "gave_up": gave_up, "current": self.current,
                "paused": self.pause_reason if self.paused else ""}

    # ---- 처리 루프 ----
    def _next_job(self) -> Job | None:
        now = datetime.now().astimezone()
        for job in all_jobs():
            if job.status not in PROCESSABLE or job.data.get("gave_up"):
                continue
            nra = job.data.get("next_retry_at")
            if nra and datetime.fromisoformat(nra) > now:
                continue
            return job
        return None

    def _seconds_until_next_retry(self) -> float:
        now = datetime.now().astimezone()
        waits = []
        for job in all_jobs():
            nra = job.data.get("next_retry_at")
            if job.status in PROCESSABLE and nra and not job.data.get("gave_up"):
                waits.append((datetime.fromisoformat(nra) - now).total_seconds())
        return max(1.0, min(waits)) if waits else 300.0

    def run(self) -> None:
        while not self._stop_event.is_set():
            if self._paused.is_set():  # 노트북을 닫은 동안은 아무것도 하지 않는다
                self._wake.wait()
                self._wake.clear()
                continue
            job = self._next_job()
            if job is None:
                self._label_inbox()
                self._wake.wait(timeout=min(self._seconds_until_next_retry(), 300.0))
                self._wake.clear()
                continue
            self._process(job)
            self.current = None
            self.current_id = None
            self._changed()

    def _label_inbox(self, every: float = INBOX_LABEL_EVERY_SEC) -> None:
        """할 일이 없을 때 가끔(기본 10분): 팀원이 보낸 전사문에도 라벨을 붙인다. Gmail을 연결했을 때만."""
        now = time.monotonic()
        if self._inbox_at and now - self._inbox_at < every:
            return
        self._inbox_at = now
        try:
            cfg = load_config()
            if "gmail" not in output.resolve_delivery(cfg):
                return
            svc = gmail_service(get_credentials(interactive=False))
            mailer.label_received(svc, cfg["labels"]["root"])
        except AuthRequired:
            pass
        except Exception as e:  # 네트워크 끊김 등: 다음 차례에 다시
            log.info("받은 전사문 라벨 정리 건너뜀: %s", e)

    def _changed(self) -> None:
        try:
            self.on_change()
        except Exception:
            log.exception("on_change 실패")

    def _process(self, job: Job) -> None:
        cfg = load_config()
        try:
            while job.status in PROCESSABLE:
                if self._paused.is_set():
                    return
                self.current = (job.title, step_label(job.status))
                self.current_id = job.id
                self._changed()
                if job.status == "recorded":
                    if not self._compress(job, cfg):
                        return
                elif job.status == "compressed":
                    self._transcribe(job, cfg)
                elif job.status == "transcribed":
                    self._deliver(job, cfg)
                elif job.status == "sent":
                    self._cleanup(job)
                    return
        except proc.Cancelled:
            log.info("일시 정지로 처리 중단: %s (%s 단계부터 다시 함)", job.id, STEP_LABEL.get(job.status, job.status))
        except Exception as e:
            if self._paused.is_set():  # 멈추는 도중에 난 오류(네트워크 끊김 등)는 실패로 세지 않음
                log.info("일시 정지 중 오류, 다시 시작하면 이어서 처리: %s (%s)", job.id, e)
                return
            self._schedule_retry(job, cfg, e)

    def _schedule_retry(self, job: Job, cfg: dict, err: Exception) -> None:
        """실패하면 정해진 횟수(retry_delays_sec 개수)만 자동으로 다시 시도하고, 그 뒤에는 멈춘다."""
        delays = cfg.get("retry_delays_sec") or [60, 300, 900]
        job.data["attempts"] = int(job.data.get("attempts", 0)) + 1  # 발송 중복 확인용 (줄이지 않음)
        job.data["auto_retries"] = int(job.data.get("auto_retries", 0)) + 1
        job.data["last_error"] = f"{type(err).__name__}: {err}"[:1000]
        if isinstance(err, AuthRequired):
            job.data["next_retry_at"] = None
            job.data["gave_up"] = True  # 계정을 다시 연결하면 그때 처리
            job.save()
            log.warning("Google 인증 필요로 대기: %s", job.id)
            if not self._auth_notified:
                self._auth_notified = True
                notify(i18n.app_name(),
                       i18n.t("콘솔에서 'Google 계정 연결'을 눌러 주세요. 연결되면 이어서 발송합니다.",
                                "Select 'Connect Google account' in the console. Sending will resume after connection."),
                       i18n.t("Google 계정 연결 필요", "Google account connection required"))
            return
        if job.data["auto_retries"] > len(delays):
            job.data["next_retry_at"] = None
            job.data["gave_up"] = True
            job.save()
            log.exception("작업 실패 %s — 자동 재시도 %d회를 다 써서 멈춤", job.id, len(delays))
            notify(
                i18n.t("미팅 녹취 처리 실패", "Meeting Recorder processing failed"),
                i18n.t(f"{job.title}: 자동 재시도를 멈췄어요. 파일은 보관 중이며, 콘솔을 열거나 '다시 시도'를 누르면 이어서 처리합니다.",
                         f"{job.title}: Automatic retries stopped. Files are safe. Open the console or select 'Retry' to continue."),
            )
            return
        delay = delays[job.data["auto_retries"] - 1]
        job.data["next_retry_at"] = (datetime.now().astimezone() + timedelta(seconds=delay)).isoformat(
            timespec="seconds"
        )
        job.save()
        log.exception("작업 실패 %s (자동 재시도 %d/%d, %d초 후)", job.id, job.data["auto_retries"], len(delays), delay)

    # ---- 단계 ----
    def _compress(self, job: Job, cfg: dict) -> bool:
        rec = job.data["recording"]
        pcm = job.file(PCM)
        sr = int(rec.get("samplerate", 48000))
        if not pcm.exists():
            if job.file(M4A).exists() or job.file(WAV16K).exists():  # 이전에 이 단계까지 했던 경우
                job.set_status("compressed")
                return True
            raise FileNotFoundError(i18n.t(f"녹음 파일이 없습니다: {pcm}",
                                               f"Recording file is missing: {pcm}"))
        min_sec = float(cfg.get("min_duration_sec", 30))
        if pcm.stat().st_size < sr * 2 * min_sec:  # 너무 짧은 녹음: 발송·기록 없이 지운다
            log.info("%d초 미만 녹음이라 발송하지 않고 삭제", int(min_sec))
            notify(i18n.app_name(), i18n.t(f"{int(min_sec)}초 미만 녹음이라 저장하지 않고 지웠어요.",
                                                f"Recording was under {int(min_sec)} seconds, so it was deleted without saving."))
            job.delete()
            return False
        if keep_audio(cfg):  # 보낼 녹음 파일(m4a)은 보관할 때만 만든다
            audio.pcm_to_m4a(pcm, sr, job.file(M4A), cfg["audio"]["bitrate"], cfg["audio"].get("normalize", True))
        audio.pcm_to_wav16k(pcm, sr, job.file(WAV16K))
        job.set_status("compressed")
        return True

    def _transcribe(self, job: Job, cfg: dict) -> None:
        if self.model_download is not None and self.model_download.state == "downloading":
            self.current = (job.title, i18n.t("받아쓰기 모델 내려받는 중", "Downloading transcription model"))
            self._changed()
            self.model_download.wait()
        src = job.file(WAV16K)
        if not src.exists():
            if job.file(PCM).exists():
                audio.pcm_to_wav16k(job.file(PCM), int(job.data["recording"]["samplerate"]), src)
            else:  # 원본 PCM이 없으면 압축본(m4a)에서 만든다
                audio.to_wav16k(job.file(M4A), src)
        segments, info = transcribe.run_whisper(src, cfg, job.title)
        job.data["transcript"] = info  # 전사 언어 (메일 본문에 표시)
        job.file(SEGMENTS).write_text(json.dumps(segments, ensure_ascii=False), encoding="utf-8")
        job.set_status("transcribed")
        if not keep_audio(cfg):  # 전사문만 남긴다: 녹음 파일은 여기서 모두 지운다
            for name in (PCM, WAV16K, M4A):
                job.file(name).unlink(missing_ok=True)
            log.info("전사 완료, 녹음 파일 삭제: %s", job.id)
        elif job.file(M4A).exists():
            # m4a와 전사 결과가 생겼으니 중간 파일(raw PCM, 16kHz WAV)은 지운다. 발송용 m4a는 발송 확인 전까지 보관.
            for name in (PCM, WAV16K):
                job.file(name).unlink(missing_ok=True)

    def _write_transcript(self, job: Job) -> str:
        """전사문 파일(미팅 정보 + 받아쓰기)을 만들고 받아쓰기 본문을 돌려준다."""
        segments = json.loads(job.file(SEGMENTS).read_text(encoding="utf-8"))
        transcript_text = transcribe.segments_to_text(segments)
        header = mailer.meeting_info_text(job.data, [])
        summary_text = summary.format_text(job.data.get("summary"), i18n.lang())
        middle = f"{summary_text}\n\n" if summary_text else ""
        job.file(TRANSCRIPT).write_text(
            f"{header}\n\n{middle}{'─' * 40}\n\n{transcript_text}\n", encoding="utf-8"
        )
        return transcript_text

    def _summarize(self, job: Job, cfg: dict) -> None:
        """요약은 최대 두 번 시도하되 실패해도 저장·발송을 계속한다."""
        if job.data.get("summary") is not None:
            return
        engine = prefs.summary_engine()
        if engine == "off":
            return
        try:
            segments = json.loads(job.file(SEGMENTS).read_text(encoding="utf-8"))
            speech_chars = sum(len(str(segment.get("text") or "").strip()) for segment in segments)
            if not segments or speech_chars < 200:
                job.data["summary"] = {"skipped": "short"}
                job.save()
                return
            previous_current = self.current
            self.current = (job.title, i18n.t("요약 만드는 중", "Writing summary"))
            self._changed()
            try:
                transcript_text = transcribe.segments_to_text(segments)
                term_path = str((cfg.get("live") or {}).get("terms_file") or DATA_DIR / "terms.csv")
                glossary = claudecli.glossary_lines(terms.load(term_path))
                result = summary.summarize(
                    transcript_text, job.title, engine, glossary,
                    timeout=float((cfg.get("summary") or {}).get("timeout_sec", 240)),
                )
            finally:
                self.current = previous_current
                self._changed()
        except proc.Cancelled:
            raise
        except Exception as e:
            attempts = int(job.data.get("summary_attempts", 0)) + 1
            job.data["summary_attempts"] = attempts
            if attempts >= 2:
                job.data["summary"] = {"error": str(e)}
            job.save()
            log.warning("요약 실패 (발송은 계속): %s", e)
            return
        job.data["summary"] = result
        job.save()
        log.info("요약 완료: %s, %.1f초, $%.4f", result["engine"], result["sec"], result["cost_usd"])

    def _deliver(self, job: Job, cfg: dict) -> None:
        """결과 보내기: 내 맥 폴더 및/또는 Gmail (설정 delivery, 기본은 Google 연결 여부로 자동)."""
        self._summarize(job, cfg)
        delivery = job.data.get("delivery") or output.resolve_delivery(cfg)
        job.data["delivery"] = delivery  # 재시도 중에 바뀌지 않게
        if output.archive_enabled(cfg) and not job.data.get("archived_transcript"):
            # 발송보다 먼저: 메일이 실패해도 전사문은 맥에 남는다
            self._write_transcript(job)
            try:
                path = output.archive_transcript(job.data, job.file(TRANSCRIPT), cfg)
            except OSError as e:  # '문서' 폴더 접근 거부 등: 보관만 못 하고 발송은 계속한다
                log.warning("전사문 보관 실패 (발송은 계속): %s", e)
                if not job.data.get("archive_error"):
                    ko_help = ("'문서' 폴더에 저장할 수 있는지 확인해 주세요." if IS_WINDOWS else  # i18n: keep
                               "시스템 설정 → 개인정보 보호 및 보안 → 파일 및 폴더에서 '문서' 접근을 허용해 주세요.")  # i18n: keep
                    en_help = ("Check access to the Documents folder." if IS_WINDOWS else
                               "Allow Documents access in System Settings → Privacy & Security → Files & Folders.")
                    notify(i18n.app_name(), i18n.t(
                        f"{job.title}: 전사문을 보관 폴더에 저장하지 못했어요. {ko_help}",
                        f"{job.title}: Could not save the transcript to the archive folder. {en_help}"))
                job.data["archive_error"] = str(e)[:300]
            else:
                job.data["archived_transcript"] = str(path)
                job.data.pop("archive_error", None)
                log.info("전사문 보관: %s", path)
            job.save()
        live_jsonl = job.dir / "live.jsonl"
        if (job.data.get("archived_transcript") and not job.data.get("archived_live")
                and live_jsonl.exists() and live_jsonl.stat().st_size):
            try:
                from .live import live_record_text

                events = [json.loads(line) for line in live_jsonl.read_text(encoding="utf-8").splitlines() if line.strip()]
                transcript_path = Path(job.data["archived_transcript"])
                live_path = transcript_path.with_name(
                    transcript_path.stem + i18n.t(" 실시간 번역", " live translation") + ".txt"
                )
                live_path.write_text(live_record_text(events, job.title), encoding="utf-8")
            except Exception as e:
                log.warning("실시간 번역 기록 보관 실패 (발송은 계속): %s", e)
            else:
                job.data["archived_live"] = str(live_path)
                job.save()
                log.info("실시간 번역 기록 보관: %s", live_path)
        if "folder" in delivery and not job.data.get("saved_folder"):
            self._write_transcript(job)
            m4a = job.file(M4A) if keep_audio(cfg) and job.file(M4A).exists() else None
            folder = output.save_to_folder(job.data, m4a, job.file(TRANSCRIPT), cfg)
            job.data["saved_folder"] = str(folder)
            job.save()
            log.info("폴더에 저장: %s", folder)
        if "gmail" in delivery:
            self._send(job, cfg)
        job.data["last_error"] = None
        job.set_status("sent")

    def _send(self, job: Job, cfg: dict) -> None:
        svc = gmail_service(get_credentials(interactive=False))
        # 보내는 사람은 항상 연결된 계정, 받는 사람은 설정의 my_email(비어 있으면 연결된 계정)
        my_email = job.data.get("account") or mailer.my_address(svc)
        job.data["account"] = my_email
        # 받는 사람: 녹음할 때 콘솔에서 고른 주소·그룹(기본 받는 메일) → 설정의 my_email → 연결된 계정
        fallback = [(cfg.get("my_email") or "").strip() or my_email]
        chosen = job.data.get("recipients") or fallback
        job.data["recipients"] = chosen
        to_email = prefs.expand_recipients(chosen) or fallback  # '#채널' 그룹은 멤버 주소로 펼침
        # 외부 미팅이면 팀 계정에도 (설정에서 끄거나 녹음 중에 이번 미팅만 뺄 수 있음). 재시도 중에 바뀌지 않게 처음 정한 값을 쓴다
        if "team_email" not in job.data:
            job.data["team_email"] = prefs.team_recipient(
                job.data.get("meeting"), cfg, my_email, job.data.get("send_team")
            )
        team = job.data["team_email"]
        send_to = list(dict.fromkeys([*to_email, *([team] if team else [])]))
        job.data["sent_to"] = send_to

        # 라벨은 처음 정한 그대로 쓴다 (재시도 중에 바뀌지 않게)
        label_names = job.data.get("label_names") or []
        if not label_names and not labels.per_client(cfg):
            label_names = labels.full_label_names([], cfg)  # '미팅녹취' 하나
        elif not label_names:
            learned = labels.load_learned(LEARNED_LABELS_PATH)
            sub = labels.classify(job.data["meeting"], cfg, my_email, learned)
            labels.save_learned(LEARNED_LABELS_PATH, learned)
            label_names = labels.full_label_names(sub, cfg)
        groups = [g for g in chosen if str(g).startswith("#")]
        if not job.data.get("label_names"):  # '#team-room'으로 보내면 '미팅녹취/team-room'도
            root = cfg["labels"]["root"]
            label_names = list(dict.fromkeys([*label_names, *(mailer.group_label(root, g) for g in groups)]))
        job.data["label_names"] = label_names
        label_map = mailer.ensure_labels(svc, label_names)
        label_ids = list(dict.fromkeys(label_map.values()))
        job.save()

        transcript_text = self._write_transcript(job)

        date = datetime.fromisoformat(job.data["recording"]["started_at"])
        stem = f"{date:%Y-%m-%d}_{mailer.safe_filename(job.title)}"
        max_bytes = int(float(cfg["mail"]["max_attachment_mb"]) * 1000 * 1000)
        audio_budget = max_bytes - job.file(TRANSCRIPT).stat().st_size - 64 * 1024

        if keep_audio(cfg) and job.file(M4A).exists():
            parts: list[Path | None] = [job.file(p) for p in job.data.get("parts") or []]
            if not parts or not all(p.exists() for p in parts):
                parts = audio.split_by_size(job.file(M4A), audio_budget, job.dir, "part")
                job.data["parts"] = [p.name for p in parts]
                job.save()
        else:
            parts = [None]  # 전사문만 한 통
        total = len(parts)

        for i, part_path in enumerate(parts, start=1):
            state = job.data["sent"].setdefault(str(i), {})
            if not state.get("message_id"):
                token = mailer.token_for(job.id, i, total)
                mid = mailer.find_sent(svc, token) if job.data.get("attempts") else None
                if mid:
                    log.info("이미 발송된 메일 발견(%s), 재발송하지 않음", mid)
                else:
                    msg = mailer.build_message(
                        job=job.data,
                        my_email=my_email,
                        to_email=send_to,
                        part=i,
                        total=total,
                        audio_path=part_path,
                        audio_filename=f"{stem}.m4a" if total == 1 else f"{stem}_{i}of{total}.m4a",
                        transcript_path=job.file(TRANSCRIPT) if i == 1 else None,
                        transcript_filename=i18n.t(f"{stem}_전사문.txt", f"{stem}_transcript.txt"),
                        transcript_text=transcript_text,
                        label_names=label_names,
                        groups=groups,
                    )
                    size = mailer.attachment_size(msg)
                    if size > max_bytes:
                        raise RuntimeError(i18n.t(f"첨부 용량 초과 ({size / 1e6:.1f}MB)",
                                                  f"Attachment limit exceeded ({size / 1e6:.1f}MB)"))
                    mid = mailer.send(svc, msg)
                state["message_id"] = mid
                job.save()
            if not state.get("labeled"):
                mailer.apply_labels(svc, state["message_id"], label_ids)
                state["labeled"] = True
                job.save()

        # 발송·라벨을 Gmail에서 다시 조회해 확인
        for i in range(1, total + 1):
            state = job.data["sent"][str(i)]
            if not mailer.verify(svc, state["message_id"], label_ids):
                state["labeled"] = False
                job.save()
                raise RuntimeError(i18n.t(f"{i}/{total}번 메일의 발송·라벨을 확인하지 못했습니다",
                                           f"Could not verify sending and labels for email {i}/{total}"))

    def _cleanup(self, job: Job) -> None:
        record = {
            "id": job.id,
            "title": job.title,
            "sent_at": _now_iso(),
            "labels": job.data.get("label_names"),
            "message_ids": [s.get("message_id") for s in job.data.get("sent", {}).values()],
            "duration_sec": job.data["recording"].get("duration_sec"),
            "recipients": job.data.get("sent_to") or job.data.get("recipients"),
            "team_email": job.data.get("team_email") or "",
            "account": job.data.get("account"),
            "source": (job.data.get("meeting") or {}).get("source"),
            "folder": job.data.get("saved_folder"),
            "transcript": job.data.get("archived_transcript"),
            "delivery": job.data.get("delivery"),
        }
        HISTORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        with open(HISTORY_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
        n = len(record["message_ids"])
        job.delete()
        log.info("처리 완료, 작업 파일 정리: %s", job.id)
        if n:
            notify(i18n.t("미팅 녹취 발송 완료", "Meeting Recorder: sent"),
                   i18n.t(f"{job.title}" + (f" ({n}통)" if n > 1 else "") + " — 메일함을 확인하세요.",
                            f"{job.title}" + (f" ({n} emails)" if n > 1 else "") + " — Check your inbox."))
        else:
            notify(i18n.t("미팅 녹취 저장 완료", "Meeting Recorder: saved"),
                   i18n.t(f"{job.title} — 문서 > 미팅녹취 폴더에 전사문을 저장했어요.",
                            f"{job.title} — Transcript saved in Documents > 미팅녹취."))  # i18n: keep
