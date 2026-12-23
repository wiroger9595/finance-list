from __future__ import annotations

from datetime import date, datetime, timezone

from app.periods import parse_period_from_sheet_name, week_period


def test_saturday_starts_a_new_period():
    # 2026-12-12 是週六
    at = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
    assert week_period(at) == (date(2026, 12, 12), date(2026, 12, 18))


def test_friday_is_the_last_day_of_the_period():
    # 2026-12-18 是週五，仍屬於 12/12 起的那一期
    at = datetime(2026, 12, 18, 10, 0, tzinfo=timezone.utc)
    assert week_period(at) == (date(2026, 12, 12), date(2026, 12, 18))


def test_taipei_saturday_early_morning_counts_as_the_new_period():
    # 台北時間 2026-12-12 01:00（週六）此刻 UTC 還是 12-11 17:00（週五）。
    # 直接拿 UTC 判會把整批資料記到上一期。
    at = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)
    assert week_period(at) == (date(2026, 12, 12), date(2026, 12, 18))


def test_period_can_span_the_new_year():
    at = datetime(2026, 12, 28, 3, 0, tzinfo=timezone.utc)
    assert week_period(at) == (date(2026, 12, 26), date(2027, 1, 1))


def test_parses_sheet_name():
    assert parse_period_from_sheet_name("20261212-20261218") == (
        date(2026, 12, 12),
        date(2026, 12, 18),
    )


def test_unparseable_sheet_name_is_not_an_error():
    assert parse_period_from_sheet_name("總表") is None
    assert parse_period_from_sheet_name("1212-1218") is None
    assert parse_period_from_sheet_name("20261299-20261218") is None


def test_naive_datetime_is_refused():
    """沒有時區的 datetime 會被當成系統本地時間，在台北的機器上剛好差 8 小時 ——
    足以把週六凌晨的批次推回上一期，也就是這個函式存在的理由。

    這個專案的 DateTime 欄位讀回來都是 naive UTC（見 app/web.py 的 _fmt_dt），
    所以誤用一點也不遙遠。
    """
    import pytest

    with pytest.raises(ValueError, match="時區"):
        week_period(datetime(2026, 12, 12, 1, 0))
