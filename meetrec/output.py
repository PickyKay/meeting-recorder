"""결과(녹음 파일·전사문)를 어디로 보낼지: 내 맥 폴더, Gmail, 또는 둘 다.

delivery 설정
  auto   : Google 계정을 연결했으면 Gmail, 아니면 폴더 (기본값 — 로그인 없이 바로 쓸 수 있게)
  folder : 폴더에만 저장 (~/Documents/미팅녹취/날짜 시각 미팅명/)
  gmail  : Gmail로만 발송 (맥에는 남기지 않음)
  both   : 폴더에 저장하고 Gmail로도 발송

전사문 보관(transcript_archive, 기본 켜짐)
  받는 곳과 상관없이 모든 미팅의 전사문을 한 폴더(~/Documents/미팅녹취/전사문)에 모아 둔다.
  Gmail로만 받아 맥에서 녹음 파일을 지워도 전사문은 맥에 남는다.
"""

from __future__ import annotations

import os
import shutil
from datetime import datetime
from pathlib import Path

from .config import CREDENTIALS_PATH, TOKEN_PATH
from .i18n import t
from .osutil import documents_dir

DEFAULT_DIR = "~/Documents/미팅녹취"  # i18n: keep


def google_connected() -> bool:
    return TOKEN_PATH.exists() and CREDENTIALS_PATH.exists()


def resolve_delivery(cfg: dict) -> list[str]:
    want = str(cfg.get("delivery", "auto")).strip().lower()
    if want == "folder":
        return ["folder"]
    if want == "gmail":
        return ["gmail"]
    if want == "both":
        return ["folder", "gmail"]
    return ["gmail"] if google_connected() else ["folder"]


def output_dir(cfg: dict) -> Path:
    d = str(cfg.get("output_dir") or DEFAULT_DIR)
    if d.replace("\\", "/").startswith("~/Documents/"):  # 윈도우는 '문서' 폴더가 OneDrive 아래일 수 있다
        return documents_dir() / d.replace("\\", "/")[len("~/Documents/"):]
    return Path(os.path.expanduser(d))


def _safe(name: str, limit: int = 60) -> str:
    bad = '\\/:*?"<>|\n\r\t'
    s = "".join(" " if c in bad else c for c in name).strip()
    # 윈도우는 점·공백으로 끝나는 이름을 못 씀
    return " ".join(s.split())[:limit].rstrip(". ") or "미팅"  # i18n: keep


def save_to_folder(job_data: dict, m4a: Path | None, transcript: Path, cfg: dict) -> Path:
    """'날짜 시각 미팅명' 폴더를 만들고 전사문(과 녹음 파일을 보관하면 녹음 파일)을 복사한다. 만든 폴더를 돌려준다."""
    started = datetime.fromisoformat(job_data["recording"]["started_at"])
    title = (job_data.get("meeting") or {}).get("title") or t("미팅", "Meeting")
    base = output_dir(cfg)
    folder = base / f"{started:%Y-%m-%d %H%M} {_safe(title)}"
    n = 2
    while folder.exists() and not (folder / ".meetrec").exists():
        folder = base / f"{started:%Y-%m-%d %H%M} {_safe(title)} ({n})"
        n += 1
    folder.mkdir(parents=True, exist_ok=True)
    (folder / ".meetrec").write_text(job_data["id"], encoding="utf-8")  # 같은 작업을 다시 저장하면 같은 폴더에
    stem = f"{started:%Y-%m-%d} {_safe(title)}"
    if m4a is not None:
        shutil.copy2(m4a, folder / f"{stem}.m4a")
    shutil.copy2(transcript, folder / t(f"{stem} 전사문.txt", f"{stem} transcript.txt"))
    return folder


def archive_enabled(cfg: dict) -> bool:
    return bool(cfg.get("transcript_archive", True))


def archive_dir(cfg: dict) -> Path:
    """전사문 보관 폴더 (비워 두면 결과 폴더 안의 '전사문')."""
    d = str(cfg.get("transcript_archive_dir") or "").strip()
    return Path(os.path.expanduser(d)) if d else output_dir(cfg) / "전사문"  # i18n: keep


def archive_transcript(job_data: dict, transcript: Path, cfg: dict) -> Path:
    """전사문을 보관 폴더에 '날짜 시각 미팅명.txt'로 저장하고 경로를 돌려준다.
    같은 작업을 다시 보관하면(재시도) 같은 파일을 덮어쓰고, 다른 미팅과 이름이 겹치면 (2)를 붙인다."""
    prev = job_data.get("archived_transcript")
    if prev and Path(prev).parent.exists():
        target = Path(prev)
    else:
        started = datetime.fromisoformat(job_data["recording"]["started_at"])
        title = (job_data.get("meeting") or {}).get("title") or t("미팅", "Meeting")
        base = archive_dir(cfg)
        base.mkdir(parents=True, exist_ok=True)
        stem = f"{started:%Y-%m-%d %H%M} {_safe(title)}"
        text = transcript.read_bytes()
        target, n = base / f"{stem}.txt", 2
        while target.exists() and target.read_bytes() != text:  # 같은 내용이면(저장 직후 꺼졌던 경우) 그 파일을 쓴다
            target, n = base / f"{stem} ({n}).txt", n + 1
    tmp = target.with_name(f".{target.name}.tmp")
    shutil.copyfile(transcript, tmp)
    os.replace(tmp, target)  # 쓰다 만 파일이 보관 폴더에 남지 않게
    return target


def is_inside_output(path: str, cfg: dict) -> bool:
    """콘솔에서 열 수 있는 경로인지 (결과 폴더·전사문 보관 폴더 안쪽만)."""
    for base in (output_dir(cfg), archive_dir(cfg)):
        try:
            if Path(path).resolve().is_relative_to(base.resolve()):
                return True
        except (OSError, ValueError):
            continue
    return False
