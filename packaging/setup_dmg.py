"""DMG 배포용 독립 실행 앱 빌드 설정 (py2app). packaging/build_dmg.sh가 부른다.

터미널 설치(install.sh)는 '별칭 앱'을 만들지만, 이건 파이썬·라이브러리·오디오 도우미를 모두 앱 안에 담는다.
"""

import os
import sys
from pathlib import Path

from setuptools import setup

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # meetrec 패키지를 찾도록
VERSION = os.environ.get("MEETREC_VERSION", "1.4.0")

PLIST = {
    "CFBundleName": "MeetingRecorder",
    "CFBundleDisplayName": "미팅 녹취",
    "CFBundleIdentifier": "com.picky.meetingrecorder",
    "CFBundleShortVersionString": VERSION,
    "CFBundleVersion": VERSION,
    "LSMinimumSystemVersion": "14.2",
    "LSArchitecturePriority": ["arm64"],
    "LSUIElement": False,
    "LSEnvironment": {"LANG": "en_US.UTF-8", "LC_CTYPE": "en_US.UTF-8", "PYTHONUTF8": "1"},
    "NSMicrophoneUsageDescription": "미팅에서 내 목소리와 회의실 소리를 녹음하기 위해 마이크를 사용합니다.",
    "NSAudioCaptureUsageDescription": "화상회의(Google Meet·Teams 등) 상대방 목소리를 녹음하기 위해 맥에서 나는 소리를 녹음합니다.",
    "NSCalendarsFullAccessUsageDescription": "지금 진행 중인 미팅의 이름과 참석자를 가져오기 위해 캘린더 일정을 읽습니다.",
    "NSCalendarsUsageDescription": "지금 진행 중인 미팅의 이름과 참석자를 가져오기 위해 캘린더 일정을 읽습니다.",
}

OPTIONS = {
    "argv_emulation": False,
    "iconfile": os.environ.get("MEETREC_ICON", str(ROOT / "resources" / "AppIcon.icns")),
    "plist": PLIST,
    # 데이터 파일이 있거나 동적으로 불러오는 패키지는 통째로 넣는다
    "packages": [
        "meetrec", "mlx_whisper", "numpy", "rumps", "_sounddevice_data", "yaml",
        "googleapiclient", "google_auth_oauthlib", "httplib2", "oauthlib",
        "requests_oauthlib", "requests", "urllib3", "certifi", "charset_normalizer", "idna", "pyparsing",
        "uritemplate", "tiktoken", "huggingface_hub", "tqdm", "more_itertools", "regex",
        "filelock", "fsspec", "packaging", "numba", "scipy",
    ],
    "includes": ["_cffi_backend", "sounddevice", "google_auth_httplib2", "ServiceManagement"],
    # __init__.py가 없는 '이름공간' 패키지(mlx·google·tiktoken_ext)는 py2app이 못 다뤄서, 빌드 뒤 통째로 복사한다
    "excludes": ["mlx", "google", "tiktoken_ext", "torch", "llvmlite", "tkinter", "matplotlib", "PIL", "IPython",
                 "pytest", "setuptools._vendor"],
    "resources": [str(ROOT / "config.example.yaml")],
}

setup(
    app=[str(ROOT / "app.py")],
    name="MeetingRecorder",
    options={"py2app": OPTIONS},
)
