"""전사 실행(별도 프로세스)과 전사문 정리."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from . import proc
from .config import SRC_DIR
from .i18n import t
from .osutil import IS_MAC, IS_WINDOWS

log = logging.getLogger(__name__)


class TranscribeError(Exception):
    pass


LANGUAGE_NAMES = {"ko": "한국어", "en": "영어", "ja": "일본어", "zh": "중국어"}  # i18n: keep
LANGUAGE_NAMES_EN = {"ko": "Korean", "en": "English", "ja": "Japanese", "zh": "Chinese"}


def language_name(code: str) -> str:
    """언어 이름. 섞인 미팅은 'en+ko'처럼 오고 '영어·한국어'로 보여 준다."""
    codes = [c for c in str(code or "").split("+") if c]
    return "·".join(t(LANGUAGE_NAMES.get(c, c), LANGUAGE_NAMES_EN.get(c, c)) for c in codes) or str(code)


def build_prompts(wcfg: dict, meeting_title: str = "") -> dict[str, str]:
    """언어별 힌트 문장 (자주 쓰는 용어 + 미팅명). 전사할 언어로 하나를 골라 쓴다."""
    ko = (wcfg.get("initial_prompt") or "").strip()
    en = (wcfg.get("initial_prompt_en") or "").strip()
    if meeting_title:
        ko = f"{ko} 미팅: {meeting_title}.".strip()  # i18n: keep
        en = f"{en} Meeting: {meeting_title}.".strip()
    return {"ko": ko, "en": en}


def _bundled_python() -> bool:
    """파이썬이 앱 번들 안에 들어 있는지 (DMG 배포판). 터미널 설치(별칭 앱)는 False."""
    exe = Path(sys.executable).resolve()
    return bool(getattr(sys, "frozen", False)) and ".app/Contents/" in str(exe)


def backend() -> str:
    """mlx(애플 칩, 맥) 또는 fw(faster-whisper CPU, 윈도우). MEETREC_WHISPER_BACKEND=fw로 맥에서도 확인할 수 있다."""
    want = os.environ.get("MEETREC_WHISPER_BACKEND", "")
    if want in ("mlx", "fw"):
        return want
    return "mlx" if IS_MAC else "fw"


def worker_command(args: list[str], module: str | None = None) -> tuple[list[str], dict]:
    """전사 프로세스 실행 명령과 추가 인자 (윈도우 설치본은 자기 자신을 --transcribe-worker로 실행)."""
    module = module or ("meetrec.transcribe_worker" if backend() == "mlx" else "meetrec.transcribe_worker_fw")
    env = dict(os.environ)
    env.setdefault("HF_HUB_DISABLE_PROGRESS_BARS", "1")
    kwargs: dict = {"env": env}
    if getattr(sys, "frozen", False) and not IS_MAC and module in (
        "meetrec.transcribe_worker", "meetrec.transcribe_worker_fw"
    ):  # PyInstaller로 묶은 윈도우 앱
        cmd = [sys.executable, "--transcribe-worker", *args]
    else:
        cmd = [sys.executable, "-m", module, *args]
        env["PYTHONPATH"] = os.pathsep.join([str(SRC_DIR)] + [p for p in sys.path if p])
        kwargs["cwd"] = str(SRC_DIR)
        if _bundled_python():  # DMG 앱(py2app 독립 번들) 안의 파이썬
            env["PYTHONHOME"] = sys.prefix
            env.pop("PYTHONUTF8", None)
    if IS_WINDOWS:  # 창 없이, 낮은 우선순위로 (전사 중에도 노트북이 느려지지 않게)
        kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.BELOW_NORMAL_PRIORITY_CLASS
    return cmd, kwargs


def run_whisper(wav16k: Path, cfg: dict, meeting_title: str = "") -> tuple[list[dict], dict]:
    """전사 결과 (정리된 구간 목록, {"language", "auto", "detection"})."""
    wcfg = cfg["whisper"]
    language = (wcfg.get("language") or "auto").strip().lower()
    terms_file = str((cfg.get("live") or {}).get("terms_file") or "")
    opts = {
        "model": wcfg["model"],
        "language": language,
        "languages": wcfg.get("languages") or ["ko", "en"],
        "prompts": build_prompts(wcfg, meeting_title),
        # 맥 전사기(transcribe_worker)가 쓰는 것: 용어표 힌트, 미팅명을 앞에 둔 힌트, 한·영이 섞인 미팅 처리
        "prompts_base": build_prompts(wcfg, ""),
        "meeting_title": meeting_title,
        "terms_file": terms_file,
        "drop_phrases": wcfg.get("drop_phrases") or [],
    }
    with tempfile.TemporaryDirectory() as td:
        opts_path = Path(td) / "opts.json"
        out_path = Path(td) / "out.json"
        opts_path.write_text(json.dumps(opts, ensure_ascii=False), encoding="utf-8")
        cmd, kwargs = worker_command([str(wav16k), str(out_path), str(opts_path)])
        r = proc.run(cmd, **kwargs)  # 잠자기에 들어가면 멈출 수 있게
        if r.returncode != 0 or not out_path.exists():
            raise TranscribeError(t(f"전사 실패 (code {r.returncode}): {r.stderr[-1500:]}",
                                    f"Transcription failed (code {r.returncode}): {r.stderr[-1500:]}"))
        data = json.loads(out_path.read_text(encoding="utf-8"))
    det = data.get("detection") or {}
    log.info("전사 완료: 구간 %d개, 언어 %s%s", len(data["segments"]), data.get("language"),
             f" (자동 판별 {det.get('scores')}, 구간 {det.get('windows')}개)" if det else "")
    info = {"language": data.get("language"), "auto": language in ("", "auto"), "detection": det,
            "mixed": bool(data.get("mixed"))}
    segments = clean_segments(data["segments"], wcfg.get("drop_phrases") or [])
    return fix_terms(segments, terms_file, str(data.get("language") or ""), meeting_title), info


def fix_terms(segments: list[dict], terms_file: str, language: str, meeting_title: str = "") -> list[dict]:
    """전사 구간의 고유명사를 용어표로 바로잡고, 힌트를 그대로 되뇐 구간('미팅.')을 뺀다."""
    from . import terms as terms_table

    rows = terms_table.load(terms_file) if terms_file else []
    echoes = {_normalize_text(x) for x in ("미팅", "Meeting", meeting_title) if x}  # i18n: keep
    out: list[dict] = []
    for seg in segments:
        text = seg["text"]
        if _normalize_text(text) in echoes:
            continue
        if rows:
            lang = seg.get("language") or language.split("+")[0] or "ko"
            text = terms_table.correct(terms_table.fix(text, rows, lang), rows, lang)
        out.append({**seg, "text": text})
    return out


def _normalize_text(s: str) -> str:
    return "".join(ch for ch in s if ch.isalnum())


def clean_segments(segments: list[dict], drop_phrases: list[str]) -> list[dict]:
    """무음 구간 환각과 연속 반복 문장을 걸러낸다."""
    drops = {_normalize_text(p) for p in drop_phrases}
    out: list[dict] = []
    repeat = 0
    for s in segments:
        text = s["text"].strip()
        if not text:
            continue
        if s.get("no_speech_prob", 0) > 0.6 and s.get("avg_logprob", 0) < -1.0:
            continue
        if _normalize_text(text) in drops:
            continue
        if out and _normalize_text(out[-1]["text"]) == _normalize_text(text):
            repeat += 1
            if repeat >= 2:  # 같은 문장이 3번 이상 연속이면 버림
                continue
        else:
            repeat = 0
        out.append({**s, "text": text})
    return out


def fmt_ts(sec: float) -> str:
    sec = int(sec)
    return f"{sec // 3600:02d}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def segments_to_text(segments: list[dict]) -> str:
    if not segments:
        return t("(인식된 발화가 없습니다)", "(No speech was recognized)")
    return "\n".join(f"[{fmt_ts(s['start'])}] {s['text']}" for s in segments)
