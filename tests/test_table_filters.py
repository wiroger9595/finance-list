from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.models import Contract
from app.table_filters import FilterField, apply_filters, parse_values


FIELDS = [
    FilterField("q", "關鍵字", "text", ("buy_account", "client_name")),
    FilterField("sell_account", "賣出帳號", "text", ("sell_account",)),
    FilterField("trade_date", "進場日期", "date_range", ("trade_date",)),
    FilterField("amount_usd", "金額(US$)", "money_range", ("amount_usd",)),
    FilterField("fx_rate", "匯率", "number_range", ("fx_rate",)),
    FilterField("bonus_day", "紅利日", "select", ("bonus_day",)),
]


@pytest.fixture
def rows(session):
    session.add_all([
        Contract(buy_account="22168", trade_date=date(2026, 12, 21), sell_account="22169",
                 client_name="素", amount_usd=100_000_000_000, bonus_day="每月 22 號",
                 fx_rate="32.19"),
        Contract(buy_account="22501", trade_date=date(2026, 11, 13), sell_account="22502",
                 client_name="憶3", amount_usd=20_000_000_000, bonus_day="每月 14 號",
                 fx_rate="31.74"),
        Contract(buy_account="22588", trade_date=date(2025, 6, 1), sell_account="22589",
                 client_name="張宜", amount_usd=50_000_000_000, bonus_day="每月14 號",
                 fx_rate="30.50"),
    ])
    session.commit()


def run(session, raw):
    values, errors = parse_values(FIELDS, raw)
    stmt = apply_filters(select(Contract), FIELDS, values, Contract)
    return session.scalars(stmt).all(), errors


def test_no_filters_returns_everything(session, rows):
    found, errors = run(session, {})
    assert len(found) == 3 and errors == {}


def test_keyword_matches_any_of_its_columns(session, rows):
    assert [c.buy_account for c in run(session, {"q": "憶"})[0]] == ["22501"]
    assert [c.buy_account for c in run(session, {"q": "22168"})[0]] == ["22168"]


def test_date_range_includes_both_ends(session, rows):
    found, _ = run(session, {"trade_date.from": "2026-11-13", "trade_date.to": "2026-12-21"})
    assert len(found) == 2
    found, _ = run(session, {"trade_date.from": "2026-11-14"})
    assert [c.buy_account for c in found] == ["22168"]


def test_money_range_takes_plain_dollars_not_micros(session, rows):
    found, _ = run(session, {"amount_usd.min": "50000"})
    assert {c.buy_account for c in found} == {"22168", "22588"}
    found, _ = run(session, {"amount_usd.min": "20000", "amount_usd.max": "50000"})
    assert {c.buy_account for c in found} == {"22501", "22588"}


def test_number_range_compares_numerically_not_as_text(session, rows):
    # fx_rate 存的是字串，"9" > "31.74" 若用字串比就會錯
    found, _ = run(session, {"fx_rate.min": "31"})
    assert {c.buy_account for c in found} == {"22168", "22501"}


def test_select_matches_exactly(session, rows):
    found, _ = run(session, {"bonus_day": "每月 22 號"})
    assert [c.buy_account for c in found] == ["22168"]


def test_blank_value_is_the_same_as_absent(session, rows):
    assert len(run(session, {"amount_usd.min": "", "q": "  "})[0]) == 3


def test_bad_value_is_ignored_and_reported_while_others_still_apply(session, rows):
    found, errors = run(session, {"amount_usd.min": "abc", "q": "22168"})
    # 壞條件不套用，但其他條件照常生效 —— 而且一定要講出來
    assert [c.buy_account for c in found] == ["22168"]
    assert "amount_usd.min" in errors


def test_bad_date_is_reported(session, rows):
    found, errors = run(session, {"trade_date.from": "2026-13-01"})
    assert len(found) == 3
    assert "trade_date.from" in errors
