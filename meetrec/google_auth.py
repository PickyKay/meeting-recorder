"""Google OAuth 토큰 관리 (Calendar 읽기 + Gmail 발송/라벨)."""

from __future__ import annotations

import logging
import os
import threading

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

from .config import CREDENTIALS_PATH, TOKEN_PATH
from .i18n import t

log = logging.getLogger(__name__)

SCOPES = [
    "https://www.googleapis.com/auth/calendar.readonly",
    "https://www.googleapis.com/auth/gmail.modify",
]

_lock = threading.Lock()


class AuthRequired(Exception):
    """Google 계정 연결(브라우저 승인)이 필요한 상태."""


def _save(creds: Credentials) -> None:
    TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = TOKEN_PATH.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    os.replace(tmp, TOKEN_PATH)


def has_client_secret() -> bool:
    return CREDENTIALS_PATH.exists()


def get_credentials(interactive: bool = False) -> Credentials:
    """저장된 토큰을 쓰고, 만료됐으면 갱신한다.

    interactive=True면 토큰이 없을 때 브라우저를 열어 승인을 받는다(시간이 걸리므로 백그라운드 스레드에서 호출).
    """
    with _lock:
        creds = None
        if TOKEN_PATH.exists():
            try:
                creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), SCOPES)
            except Exception:
                log.exception("token.json을 읽지 못함")
                creds = None
        if creds and creds.valid and set(SCOPES).issubset(set(creds.scopes or SCOPES)):
            return creds
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
                _save(creds)
                return creds
            except RefreshError:
                log.warning("토큰 갱신 실패, 재승인 필요")
                creds = None
        if not interactive:
            raise AuthRequired(t("Google 계정 연결이 필요합니다", "Connect a Google account"))
        if not CREDENTIALS_PATH.exists():
            raise AuthRequired(t(f"OAuth 클라이언트 파일이 없습니다: {CREDENTIALS_PATH}",
                                 f"OAuth client file is missing: {CREDENTIALS_PATH}"))
        flow = InstalledAppFlow.from_client_secrets_file(str(CREDENTIALS_PATH), SCOPES)
        creds = flow.run_local_server(
            port=0,
            open_browser=True,
            timeout_seconds=600,
            authorization_prompt_message="",
            success_message=t("연결이 완료되었습니다. 이 창을 닫아도 됩니다.",
                              "Connection complete. You can close this window."),
        )
        if not creds:
            raise AuthRequired(t("승인이 완료되지 않았습니다", "Authorization was not completed"))
        _save(creds)
        return creds


def gmail_service(creds: Credentials):
    return build("gmail", "v1", credentials=creds, cache_discovery=False)


def calendar_service(creds: Credentials):
    return build("calendar", "v3", credentials=creds, cache_discovery=False)
