"""一期的起訖：週六到週五。

純函式：給日期回期間，不碰 DB 也不碰 FastAPI。產週報表時用它把人挑的任何
一天換算成那一期的起訖。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from app.config import get_settings
from app.models import utcnow

# 週六 = weekday() 5
_PERIOD_START_WEEKDAY = 5


def period_of(day: date) -> tuple[date, date]:
    """`day` 所在那一期的（起日, 迄日）。

    給哪一天都行 —— 畫面上的日期輸入框讓人挑的是「進場日期」或「這一期裡的
    某一天」，不是期間的起日；要求對方自己回想那一週是幾號開始的，等於逼人翻月曆。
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
