from __future__ import annotations

import io
from datetime import date

import openpyxl
import pytest

from app import crm
from app.crm import (
    CSV_COLUMNS,
    DEFAULT_CHANNEL,
    Movement,
    from_amount,
    to_csv,
    to_xlsx,
    validate,
    validate_all,
)

PERIOD = {"period_start": date(2026, 12, 13), "period_end": date(2026, 12, 19)}


def movement(**overrides) -> Movement:
    base = {
        "direction": "credit", "target": "trading", "user_email": "",
        "account_number": "22168", "amount_micros": 1_200_000_000,
        "principal_channel": DEFAULT_CHANNEL, "note": "測試",
    }
    return Movement(**{**base, **overrides})


def test_positive_amount_is_credit_negative_is_debit():
    """方向由正負號決定，金額一律出絕對值 —— CSV 不收負數（需求第 6 節）。"""
    credit = from_amount(amount_micros=1_200_000_000, account_number="22168",
                         field="subtotal", **PERIOD)
    debit = from_amount(amount_micros=-50_250_000, account_number="22168",
                        field="subtotal", **PERIOD)
    assert (credit.direction, credit.amount) == ("credit", "1200.00")
    assert (debit.direction, debit.amount) == ("debit", "50.25")


def test_trading_fills_account_and_leaves_email_empty():
    row = from_amount(amount_micros=1_000_000, account_number="22168",
                      field="subtotal", **PERIOD)
    assert row.target == "trading"
    assert row.account_number == "22168"
    assert row.user_email == ""
    assert row.principal_channel == "profit"


def test_note_carries_period_and_field_name():
    row = from_amount(amount_micros=1_000_000, account_number="22168",
                      field="mt_debit", **PERIOD)
    assert row.note == "2026-12-13~2026-12-19 MT扣帳"


def test_csv_has_exactly_the_template_columns_in_order():
    text = to_csv([movement()]).decode("utf-8")
    assert text.splitlines()[0] == ",".join(CSV_COLUMNS)
    assert text.splitlines()[1] == "credit,trading,,22168,1200.00,profit,測試"


def test_csv_has_no_bom():
    """帶 BOM 的話 CRM 讀到的第一個欄名會是 ﻿direction。"""
    raw = to_csv([movement()])
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert raw.startswith(b"direction,")


def test_note_with_comma_is_quoted():
    """半形逗號是 CSV 的分隔符，不包引號會把一列拆成兩欄。"""
    text = to_csv([movement(note="更正, 含逗號的備註")]).decode("utf-8")
    assert '"更正, 含逗號的備註"' in text


def test_fullwidth_comma_is_not_quoted():
    """全形逗號不是分隔符，照標準 CSV 規則不該加引號。

    CRM 範本那列 `"更正，含逗號的備註"` 用的是全形逗號卻包了引號 —— 範本自己
    不精確。這裡照標準規則走（crm-問題清單 B6 正是在問這件事）；若 CRM 的
    解析器真的把全形逗號當分隔符，改的是這個測試與 to_csv，不是其他地方。
    """
    text = to_csv([movement(note="更正，含逗號的備註")]).decode("utf-8")
    assert "更正，含逗號的備註" in text
    assert '"更正，' not in text


def test_note_with_quotes_and_newline_survives():
    """引號要被跳脫成兩個，換行要包在引號裡 —— 否則一列會變成兩列。"""
    text = to_csv([movement(note='他說 "好", 然後\n換行')]).decode("utf-8")
    assert '"他說 ""好"", 然後\n換行"' in text


def test_account_keeps_leading_zeros():
    text = to_csv([movement(account_number="0012345")]).decode("utf-8")
    assert ",0012345," in text


@pytest.mark.parametrize("overrides,expected", [
    ({"account_number": ""}, "target 是 trading，account_number 必填"),
    ({"target": "wallet", "account_number": ""}, "target 是 wallet，user_email 必填"),
    ({"target": "wallet", "user_email": "a@b.c"}, "user_email 與 account_number 只能擇一"),
    ({"amount_micros": 0}, "amount 必須是正數"),
    ({"amount_micros": -1}, "amount 必須是正數"),
    # 正的但不足一分錢：寫進 CSV 會變成 0.00，CRM 收到一筆 0 元入金，
    # 而且 CSV 的金額加總會跟批次總額對不起來
    ({"amount_micros": 4_000}, "amount 不足一分錢（4000 micros），寫進 CSV 會變成 0.00"),
    ({"direction": "in"}, "direction 不合法：'in'"),
    ({"target": "bank", "account_number": "1"}, "target 不合法：'bank'"),
    ({"principal_channel": "paypal"}, "principal_channel 不合法：'paypal'"),
])
def test_validation_catches_bad_rows(overrides, expected):
    assert expected in validate(movement(**overrides))


def test_blank_channel_is_allowed():
    """principal_channel 可不填；有填才檢查。"""
    assert validate(movement(principal_channel="")) == []


def test_one_cent_is_fine():
    """剛好一分錢要過 —— 擋的是量化後變成 0 的，不是小額。"""
    assert validate(movement(amount_micros=10_000)) == []
    assert movement(amount_micros=10_000).amount == "0.01"


def test_valid_row_has_no_problems():
    assert validate(movement()) == []


def test_validate_all_reports_row_numbers():
    rows = [movement(), movement(account_number=""), movement(amount_micros=0)]
    found = validate_all(rows)
    assert [index for index, _, _ in found] == [2, 3]


def test_xlsx_mirrors_the_csv_columns():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx([movement()])))
    ws = wb.active
    assert [c.value for c in ws[1]] == list(CSV_COLUMNS)
    # 金額維持文字，與 CSV 完全一致
    assert ws.cell(row=2, column=5).value == "1200.00"


# ─── 台幣欄位換回美元（2026-12-29 Robert 拍板）──────────────────────────

def test_a_twd_column_is_converted_with_the_row_s_own_rate():
    """NT$4,699 ÷ 31.325 = US$150.01。用那一列自己的匯率，不是另外挑一個。"""
    assert crm.to_usd_micros(4_699_000_000, field="subtotal", fx_rate="31.325") == 150_007_981


def test_the_usd_column_is_left_alone():
    """MT扣帳本來就是美元，再除一次匯率就是少發 31 倍。"""
    assert crm.to_usd_micros(150_000_000, field="mt_debit", fx_rate="31.325") == 150_000_000


def test_a_negative_amount_keeps_its_sign():
    """扣回也要換 —— 方向是 from_amount 的事，這裡只管幣別。"""
    assert crm.to_usd_micros(-5_000_000_000, field="subtotal", fx_rate="32.19") == -155_327_742


def test_a_missing_rate_refuses_instead_of_guessing():
    """換不回來就停下來：回原值是 31 倍的錯帳，回 0 是一筆 0 元入金。"""
    for bad in (None, "", "   ", "abc", "0", "-1"):
        with pytest.raises(crm.CannotConvert):
            crm.to_usd_micros(1_000_000, field="subtotal", fx_rate=bad)


def test_every_amount_field_is_either_twd_or_usd():
    """新增金額欄時忘了歸類，就會有一欄默默照台幣數字送出去。"""
    assert crm.TWD_FIELDS < set(crm.AMOUNT_FIELDS)
    assert set(crm.AMOUNT_FIELDS) - crm.TWD_FIELDS == {"mt_debit"}
