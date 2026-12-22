"""Claude Code CLI를 찾고 안전한 자식 프로세스 환경을 만든다."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def search_path() -> str:
    """앱 실행 환경의 PATH에 흔한 Claude Code 설치 경로를 더한다."""
    values = (os.environ.get("PATH") or "").split(os.pathsep)
    for value in ("/opt/homebrew/bin", "/usr/local/bin", str(Path.home() / ".local/bin")):
        if value not in values:
            values.append(value)
    return os.pathsep.join(value for value in values if value)


def find(override: str = "") -> str:
    """지정 경로나 PATH에서 claude 실행 파일을 찾는다."""
    return shutil.which(override or "claude", path=search_path()) or ""


def child_env() -> dict:
    """번들 Python 설정이 Claude CLI로 새지 않는 실행 환경."""
    env = dict(os.environ)
    env["PATH"] = search_path()
    for key in ("PYTHONHOME", "PYTHONPATH"):
        env.pop(key, None)
    return env


def glossary_lines(rows, limit: int = 400) -> list[str]:
    """용어표 행을 Claude prompt용 한 줄 표기로 바꾼다."""
    lines = []
    for row in list(rows)[:limit]:
        en, ko = str(row.get("en") or ""), str(row.get("ko") or "")
        if en and (row.get("no_translate") or row.get("guess") or not ko):
            lines.append(f"{en} [keep]" + (f" (Korean speakers say: {ko})" if ko and ko != en else ""))
        else:
            lines.append(f"{en} = {ko}" if en and ko and en != ko else en or ko)
    return lines
