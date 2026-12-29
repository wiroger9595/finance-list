"""一期的起訖：週六到週五。

期間只存在於來源檔的工作表名稱裡（如 20261212-20261218），格子裡沒有。
但表名是人取的、會忘記改，所以系統以上傳當下的日期推算為準，表名只拿來
比對示警 —— 見 spec §3。
"""

from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models import utcnow

# 週六 = weekday() 5
_PERIOD_START_WEEKDAY = 5
_SHEET_NAME_RE = re.compile(r"^(\d{8})-(\d{8})$")


def period_of(day: date) -> tuple[date, date]:
    """`day` 所在那一期的（起日, 迄日）。

    給哪一天都行 —— 畫面上的日期輸入框讓人挑的是「進場日期」或「週表上的某一天」，
    不是期間的起日；要求對方自己回想那一週是幾號開始的，等於逼人翻月曆。
    """
    days_since_start = (day.weekday() - _PERIOD_START_WEEKDAY) % 7
    start = day - timedelta(days=days_since_start)
    return start, start + timedelta(days=6)


def week_period(at: datetime) -> tuple[date, date]:
    """`at` 所在那一期的（起日, 迄日）。

    一律換算成台北日期再判斷：週六的邊界是給人看的邊界，台北時間週六凌晨
    0 點到 8 點在 UTC 還是週五，拿 UTC 判會把整批資料記到上一期。
    """
    if at.tzinfo is None:
        # naive 會被 astimezone 當成系統本地時間，在台北的機器上與 UTC 差 8
        # 小時 —— 剛好夠把週六凌晨的批次推回上一期，而且不會報錯
        raise ValueError(f"week_period 需要帶時區的 datetime，收到 naive 的 {at!r}")
    return period_of(at.astimezone(ZoneInfo(get_settings().display_timezone)).date())


def today() -> date:
    """台北的今天。

    跟 week_period 同一個理由：期間的邊界是給人看的邊界，拿 UTC 的日期判
    會在台北的早上 8 點前差一天。
    """
    return utcnow().astimezone(ZoneInfo(get_settings().display_timezone)).date()


def parse_period_from_sheet_name(name: str) -> tuple[date, date] | None:
    """從工作表名稱讀期間；讀不出來回 None（不是錯誤）。"""
    matched = _SHEET_NAME_RE.match(name.strip())
    if matched is None:
        return None
    try:
        start = datetime.strptime(matched.group(1), "%Y%m%d").date()
        end = datetime.strptime(matched.group(2), "%Y%m%d").date()
    except ValueError:
        return None
    return start, end

