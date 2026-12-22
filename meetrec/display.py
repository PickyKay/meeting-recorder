"""콘솔 표시용 작은 변환 (시간·소리 크기)."""

from __future__ import annotations

import math
from datetime import datetime

from . import i18n


def short_when(t: datetime, now: datetime | None = None) -> str:
    """최근 작업 시간: '오늘 09:32' / '어제 20:10' / '12/05 14:00'."""
    now = now or datetime.now().astimezone()
    days = (now.date() - t.date()).days
    if days == 0:
        return i18n.t(f"오늘 {t:%H:%M}", f"Today {t:%H:%M}")
    if days == 1:
        return i18n.t(f"어제 {t:%H:%M}", f"Yesterday {t:%H:%M}")
    return f"{t:%m/%d %H:%M}"


def meter(peak: float) -> float:
    """소리 크기(0~1 진폭)를 콘솔 막대 길이(0~1)로: -50dB 이하 → 0, 0dB 이상 → 1."""
    if peak <= 0:
        return 0.0
    return round(max(0.0, min(1.0, (20 * math.log10(peak) + 50) / 50)), 2)
