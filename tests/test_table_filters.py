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
    FilterField("bonus_day_of_month", "紅利日", "select", ("bonus_day_of_month",)),
]


@pytest.fixture
def rows(session):
    session.add_all([
        Contract(buy_account="22168", trade_date=date(2026, 12, 21), sell_account="22169",
                 client_name="素", amount_usd=100_000_000_000, bonus_day_of_month=22,
                 fx_rate="32.19"),
        Contract(buy_account="22501", trade_date=date(2026, 11, 13), sell_account="22502",
                 client_name="憶3", amount_usd=20_000_000_000, bonus_day_of_month=14,
                 fx_rate="31.74"),
        Contract(buy_account="22588", trade_date=date(2025, 6, 1), sell_account="22589",
                 client_name="張宜", amount_usd=50_000_000_000, bonus_day_of_month=14,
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
    found, _ = run(session, {"bonus_day_of_month": "22"})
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


# --- 匯率不是數字的那一列（總表列 86 的 'HKD7.83651'）---

@pytest.fixture
def row_with_text_fx_rate(session, rows):
    """Eda 標記「這列要人工指定匯率」的寫法，不是打錯字。見 mapper 的 decimal_text。"""
    session.add(
        Contract(buy_account="50183", trade_date=date(2026, 10, 21), client_name="NZ8",
                 amount_usd=140_000_000_000, bonus_day_of_month=21, fx_rate="HKD7.83651")
    )
    session.commit()


def test_a_non_numeric_rate_is_not_silently_treated_as_zero(
    session, row_with_text_fx_rate
):
    """CAST('HKD7.83651' AS NUMERIC) 在 SQLite 回 0 而且不報錯。

    於是「匯率 ≤ 35」會把它當成 0 收進來、「匯率 ≥ 30」又會把它濾掉 —— 同一列
    在兩個方向各錯一次，而它正是最需要人盯著的那一列。
    """
    found, _ = run(session, {"fx_rate.max": "35"})
    assert "50183" in {c.buy_account for c in found}

    found, _ = run(session, {"fx_rate.min": "30"})
    assert "50183" in {c.buy_account for c in found}, "待人工指定匯率的那列不該被篩掉"


def test_a_non_numeric_rate_does_not_break_the_rest_of_the_range(
    session, row_with_text_fx_rate
):
    """其他列照原本的數值比較，不因為多了一列文字就全部放行。"""
    found, _ = run(session, {"fx_rate.min": "31"})
    assert {c.buy_account for c in found} == {"22168", "22501", "50183"}


# ─── 記憶體版：給還沒存成快照的列用（2026-12-29）──────────────────────────

def in_memory(session, raw):
    """同一份欄位定義，改成在 Python 這邊比。"""
    from app.table_filters import filter_rows

    values, errors = parse_values(FIELDS, raw)
    everything = session.scalars(select(Contract)).all()
    return filter_rows(everything, FIELDS, values), errors


SAME_ANSWER_CASES = [
    {},
    {"q": "憶"},
    {"q": "225"},                                   # 帳號也要比到
    {"sell_account": "22169"},
    {"trade_date.from": "2026-01-01"},
    {"trade_date.to": "2026-01-01"},
    {"trade_date.from": "2026-11-13", "trade_date.to": "2026-11-13"},   # 含端點
    {"amount_usd.min": "50000"},
    {"amount_usd.max": "50000"},
    {"fx_rate.min": "31"},
    {"fx_rate.max": "31"},
    {"fx_rate.min": "31", "fx_rate.max": "32"},
    {"bonus_day_of_month": "14"},
    {"q": "2", "fx_rate.min": "31", "bonus_day_of_month": "14"},        # 疊加
]


@pytest.mark.parametrize("raw", SAME_ANSWER_CASES)
def test_both_paths_give_the_same_answer(session, rows, raw):
    """SQL 版與記憶體版必須答案一樣。

    兩套實作遲早會不一致，而「畫面跟匯出對不起來」是最難發現的錯（見本模組
    開頭）。週表在還沒產生快照時走記憶體版、產生之後走 SQL 版 —— 同一個畫面
    同一組條件換了底層卻換了答案，那比兩邊都錯還糟。
    """
    sql_rows, sql_errors = run(session, raw)
    mem_rows, mem_errors = in_memory(session, raw)
    assert sorted(c.buy_account for c in sql_rows) == sorted(c.buy_account for c in mem_rows)
    assert sql_errors == mem_errors


def test_a_non_numeric_value_survives_both_paths(session, rows):
    """匯率是 'HKD7.83651' 的那一列，兩邊都要留著。

    SQL 那側有 _not_a_number 的逃生口（CAST 會把它算成 0 而不報錯），記憶體
    這側也得有，不然同一列在兩個模式下一個在、一個不在。
    """
    session.add(Contract(buy_account="50034", trade_date=date(2026, 6, 12),
                         client_name="客戶ZZ6", amount_usd=25_000_000_000,
                         bonus_day_of_month=13, fx_rate="HKD7.83651"))
    session.commit()
    for raw in ({"fx_rate.min": "31"}, {"fx_rate.max": "31"}):
        sql_rows, _ = run(session, raw)
        mem_rows, _ = in_memory(session, raw)
        assert "50034" in {c.buy_account for c in sql_rows}
        assert "50034" in {c.buy_account for c in mem_rows}
