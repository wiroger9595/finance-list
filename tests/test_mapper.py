from __future__ import annotations

import pytest

from app.importing.mapper import MappingRule, apply_transform, map_row, missing_columns


def test_account_numbers_keep_leading_zeros():
    # 帳號是識別字串，掉了前導零就是另一個帳號
    assert apply_transform("0012345", "account_no", "帳號") == "0012345"


def test_money_becomes_micros():
    assert apply_transform("1,234.56", "money", "金額") == 1_234_560_000


def test_email_is_normalised_to_lowercase():
    assert apply_transform(" Alice@Example.COM ", "email", "信箱") == "alice@example.com"


@pytest.mark.parametrize("bad", ["alice", "alice@", "@example.com", "a b@c.com"])
def test_bad_email_is_an_error(bad):
    row = map_row(5, {"信箱": bad}, [MappingRule("信箱", "email", "email")])
    assert not row.ok
    assert "email" in row.errors[0].reason


def test_ambiguous_dates_are_not_guessed():
    # 03/04/2026 沒有明確格式時不該被猜成任何一邊
    row = map_row(2, {"日期": "03/04/2026"}, [MappingRule("日期", "d", "date")])
    assert not row.ok
    assert "日期格式不符" in row.errors[0].reason


def test_explicit_date_format_is_honoured():
    assert apply_transform("03/04/2026", "date:%d/%m/%Y", "日期") == "2026-04-03"


def test_iso_dates_work_without_configuration():
    assert apply_transform("2026-04-03", "date", "日期") == "2026-04-03"
    assert apply_transform("2026/04/03", "date", "日期") == "2026-04-03"


def test_required_empty_field_is_reported():
    row = map_row(9, {"金額": ""}, [MappingRule("金額", "amount", "money", required=True)])
    assert not row.ok
    assert row.errors[0].reason == "必填欄位是空的"


def test_optional_empty_field_becomes_none():
    row = map_row(9, {"備註": "  "}, [MappingRule("備註", "note", "text")])
    assert row.ok
    assert row.normalized == {"note": None}


def test_all_errors_in_a_row_are_collected_at_once():
    # 一格錯就中斷的話，使用者要匯入三次才看得到三個錯
    rules = [
        MappingRule("金額", "amount", "money"),
        MappingRule("日期", "date", "date"),
        MappingRule("信箱", "email", "email"),
    ]
    row = map_row(4, {"金額": "abc", "日期": "x", "信箱": "nope"}, rules)
    assert [e.column for e in row.errors] == ["金額", "日期", "信箱"]


def test_missing_columns_are_detected_before_row_processing():
    rules = [MappingRule("金額", "amount"), MappingRule("客戶信箱", "email")]
    assert missing_columns(rules, ["金額", "備註"]) == ["客戶信箱"]
