"""경로와 설정 파일(config.yaml) 관리."""

from __future__ import annotations

import copy
import logging
import os
import shutil
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

import yaml

from .osutil import IS_WINDOWS

APP_NAME = "MeetingRecorder"
if IS_WINDOWS:  # 녹음 파일이 커서 로밍되지 않는 LocalAppData에 둔다
    DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP_NAME
else:
    DATA_DIR = Path(os.environ.get("MEETREC_DATA_DIR") or Path.home() / "Library" / "Application Support" / APP_NAME)
JOBS_DIR = DATA_DIR / "jobs"
LOG_DIR = DATA_DIR / "logs"
CONFIG_PATH = DATA_DIR / "config.yaml"
CREDENTIALS_PATH = DATA_DIR / "credentials.json"
TOKEN_PATH = DATA_DIR / "token.json"
HISTORY_PATH = LOG_DIR / "history.jsonl"
LEARNED_LABELS_PATH = DATA_DIR / "label_names.json"  # 도메인 → 자동으로 정한 고객사 라벨 이름

SRC_DIR = Path(__file__).resolve().parent.parent
# DMG로 배포한 앱(py2app 번들)에서는 RESOURCEPATH = MeetingRecorder.app/Contents/Resources,
# 윈도우 설치본(PyInstaller)에서는 sys._MEIPASS (설치 폴더의 _internal)
if os.environ.get("RESOURCEPATH"):
    BUNDLE_RESOURCES: Path | None = Path(os.environ["RESOURCEPATH"])
elif getattr(sys, "_MEIPASS", None):
    BUNDLE_RESOURCES = Path(sys._MEIPASS)
else:
    BUNDLE_RESOURCES = None
EXAMPLE_CONFIG = (
    BUNDLE_RESOURCES / "config.example.yaml"
    if BUNDLE_RESOURCES and (BUNDLE_RESOURCES / "config.example.yaml").exists()
    else SRC_DIR / "config.example.yaml"
)
RUNTIME_DIR = Path.home() / ".meeting-recorder"
AUDIODEV_BIN = RUNTIME_DIR / "bin" / "meetrec-audiodev"

# launchd로 실행되면 PATH에 Homebrew 경로가 없으므로 직접 추가한다.
_EXTRA_PATHS = ["/opt/homebrew/bin", "/usr/local/bin"]

DEFAULTS: dict = {
    "my_email": "",
    "internal_domains": [],  # 하위 라벨(per_client)을 켤 때 '내부'로 볼 회사 도메인 (내 메일 도메인은 자동 포함)
    "delivery": "auto",  # auto: Google 연결했으면 Gmail, 아니면 내 맥 폴더 | folder | gmail | both
    "output_dir": "~/Documents/미팅녹취",
    "transcript_archive": True,  # 받는 곳과 상관없이 전사문을 맥에도 모아 둠
    "transcript_archive_dir": "",  # 비우면 output_dir 안의 '전사문' 폴더
    "capture": "auto",  # auto: macOS 14.2+는 BlackHole 없이 녹음 | blackhole
    "input_device": "MeetingRec Input",
    "output_switch": {"enabled": True, "recording_output": "MeetingRec Output"},
    "min_duration_sec": 30,  # 이보다 짧은 녹음은 발송하지 않고 파일·기록 모두 지움
    "auto_devices": True,  # 녹음용 통합 기기·다중 출력 기기를 앱이 자동으로 만들고 맞춤
    "mic_device": "",  # 비우면 맥북 내장 마이크
    "hotkey": "ctrl+alt+cmd+r",
    "hotkey_pause": "ctrl+alt+cmd+p",
    "mix": {
        "system_channels": [1, 2],
        "mic_channels": [3],
        "system_gain": 1.0,
        "mic_gain": 1.0,
    },
    "audio": {"bitrate": "32k", "normalize": True, "keep": False},  # keep: 녹음 파일도 메일·폴더로 보낼지
    "summary": {"timeout_sec": 240},
    "whisper": {
        "model": "mlx-community/whisper-large-v3-turbo",
        "language": "auto",  # auto: 녹음 여러 구간을 들어 한국어/영어 자동 판별 | ko | en
        "languages": ["ko", "en"],  # 자동 판별 후보
        "initial_prompt": "안녕하세요. 오늘 미팅에서는 TikTok Shop, GMV, campaign 일정과 KPI를 이야기하겠습니다.",
        "initial_prompt_en": "Hello. In today's meeting we'll talk about TikTok Shop, GMV, the campaign schedule and KPIs.",
        "drop_phrases": [
            "시청해주셔서 감사합니다",
            "시청해 주셔서 감사합니다",
            "구독과 좋아요 부탁드립니다",
            "MBC 뉴스 이덕영입니다",
            "Thank you for watching",
            "Thanks for watching",
            "Please subscribe",
        ],
    },
    "live": {
        "terms_file": "",
        "translate": {
            "enabled": True, "server": "llama-server", "model": "",
            "claude_timeout_sec": 4.5, "claude_rotate_every": 40,
        },
        "silence_sec": 0.5,
        "max_chunk_sec": 9.0,
        "interim_sec": 1.2,
        "context_margin_sec": 2.0,  # 말하는 중 미리 보기는 말 길이 + 이 여유(초)만큼만 읽어 빠르게. 0이면 늘 30초 분량
        "soft_cut_sec": 4.0,
        "soft_pause_sec": 0.25,
    },
    "mail": {"max_attachment_mb": 18},
    "labels": {
        "root": "미팅녹취",
        "internal": "내부",
        "no_event": "내부",
        "unmapped_policy": "auto",  # auto(도메인·미팅명으로 자동) | unclassified(전부 미분류)
        "unclassified": "미분류",
        "also_apply_root": True,
        "per_client": False,  # False: '미팅녹취' 라벨 하나만 / True: 미팅녹취/고객사명 하위 라벨도
    },
    "domain_labels": {},
    "calendar": {"source": "auto", "calendar_ids": ["primary"], "lookahead_minutes": 10},
    "retry_delays_sec": [60, 300, 900],  # 자동 재시도는 이 개수(3번)까지만. 그 뒤엔 앱을 열거나 '다시 시도'를 누를 때
}

# 윈도우: 받아쓰기는 faster-whisper(CPU), 단축키는 Ctrl+Alt+Shift+R
WINDOWS_WHISPER_MODEL = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
WINDOWS_HOTKEY = "ctrl+alt+shift+r"
if IS_WINDOWS:
    DEFAULTS["whisper"]["model"] = WINDOWS_WHISPER_MODEL
    DEFAULTS["hotkey"] = WINDOWS_HOTKEY
    DEFAULTS["capture"] = "wasapi"


def setup_environment() -> None:
    """데이터 폴더 생성, PATH 보정, 로깅 설정."""
    for d in (DATA_DIR, JOBS_DIR, LOG_DIR):
        d.mkdir(parents=True, exist_ok=True)
    path = os.environ.get("PATH", "")
    parts = path.split(os.pathsep) if path else []
    for p in reversed([] if IS_WINDOWS else _EXTRA_PATHS):
        if p not in parts:
            parts.insert(0, p)
    os.environ["PATH"] = os.pathsep.join(parts)
    # 로그인 시 자동 실행되면 로캘이 비어 있어(ASCII) 한글 기기 이름·파일명을 다루는 하위 프로세스가 깨진다.
    if "UTF-8" not in (os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG") or "").upper():
        os.environ["LANG"] = "en_US.UTF-8"
        os.environ["LC_CTYPE"] = "en_US.UTF-8"
    os.environ.setdefault("PYTHONUTF8", "1")

    root = logging.getLogger()
    if not any(isinstance(h, RotatingFileHandler) for h in root.handlers):
        handler = RotatingFileHandler(LOG_DIR / "app.log", maxBytes=2_000_000, backupCount=5, encoding="utf-8")
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    # Google 로그인 중 받는 인증 코드가 로그에 남지 않도록
    logging.getLogger("google_auth_oauthlib.flow").setLevel(logging.WARNING)


def ensure_config_file() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists() and EXAMPLE_CONFIG.exists():
        shutil.copy(EXAMPLE_CONFIG, CONFIG_PATH)


def _merge(base: dict, override: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(path: Path | None = None) -> dict:
    """설정을 읽는다. 매번 새로 읽으므로 앱을 다시 켜지 않아도 라벨 매핑 등이 반영된다."""
    path = path or CONFIG_PATH
    user: dict = {}
    if path.exists():
        with open(path, encoding="utf-8") as f:
            user = yaml.safe_load(f) or {}
    cfg = _merge(DEFAULTS, user)
    cfg["domain_labels"] = {str(k).lower().strip(): str(v) for k, v in (cfg.get("domain_labels") or {}).items()}
    cfg["internal_domains"] = [str(d).lower().strip() for d in (cfg.get("internal_domains") or [])]
    live = cfg["live"]
    if not live.get("terms_file"):
        live["terms_file"] = str(DATA_DIR / "terms.csv")
    translate = live["translate"]
    if not translate.get("model"):
        models = sorted((DATA_DIR / "models").glob("*.gguf"))
        translate["model"] = str(models[0]) if models else ""
    if IS_WINDOWS:
        _windows_overrides(cfg)
    return cfg


def _windows_overrides(cfg: dict) -> None:
    """맥용 예시 설정을 그대로 복사해 온 경우에도 윈도우에서 동작하도록 맞춘다."""
    model = str(cfg["whisper"].get("model") or "")
    if not model or model.startswith("mlx-community/"):  # mlx는 애플 칩 전용
        cfg["whisper"]["model"] = WINDOWS_WHISPER_MODEL
    if "cmd" in str(cfg.get("hotkey") or "").lower():
        cfg["hotkey"] = WINDOWS_HOTKEY
    cfg["capture"] = "wasapi"
