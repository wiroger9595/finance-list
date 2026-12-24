from __future__ import annotations

import io

import openpyxl
import pytest

from app.exporting import bonus_day_group, to_csv, to_xlsx

COLUMNS = [("trade_date", "進場日期"), ("buy_account", "買入帳號"), ("amount_usd", "金額(US$)")]
MONEY = {"amount_usd"}
ROWS = [
    {"trade_date": "2026-12-21", "buy_account": "22168", "amount_usd": 100_000_000_000,
     "bonus_day": "每月 14 號"},
    {"trade_date": "2026-11-13", "buy_account": "22501", "amount_usd": 20_000_000_000,
     "bonus_day": "每月14 號"},      # 少一個空格，原檔真的有
    {"trade_date": "2026-11-20", "buy_account": "22579", "amount_usd": 50_000_000_000,
     "bonus_day": "每月 18 號"},
]


@pytest.mark.parametrize("raw,expected", [
    ("每月 14 號", "每月 14 號"),
    ("每月14 號", "每月 14 號"),      # 同一天不得分成兩張表
    ("每月 05 號", "每月 05 號"),
    ("出金", "出金"),
    ("周年(已平倉)", "周年(已平倉)"),
    (None, "未分類"),
    ("", "未分類"),
])
def test_bonus_day_group_normalises_spacing(raw, expected):
    assert bonus_day_group(raw) == expected


def test_xlsx_splits_one_sheet_per_bonus_day():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(ROWS, COLUMNS, MONEY)))
    # 「每月 14 號」與「每月14 號」是同一天
    assert wb.sheetnames == ["每月 14 號", "每月 18 號"]
    assert wb["每月 14 號"].max_row == 3      # 標題 + 2 列
    assert wb["每月 18 號"].max_row == 2


def test_xlsx_writes_money_as_numbers_not_micros():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(ROWS, COLUMNS, MONEY)))
    ws = wb["每月 18 號"]
    assert [c.value for c in ws[1]] == ["進場日期", "買入帳號", "金額(US$)"]
    # 金額還原成元，而且是數字不是字串 —— 收到檔的人要能直接加總
    assert ws.cell(row=2, column=3).value == 50000
    assert ws.cell(row=2, column=2).value == "22579"   # 帳號保持字串，前導零才不會掉


def test_xlsx_money_columns_have_fixed_two_decimals():
    """同一欄的小數位要一致。

    Excel 的 General 格式會把 50000.0 印成 50000、0.5 印成 0.5，收到檔的人
    得自己對齊小數點才看得出金額大小（需求第 8 節）。
    """
    rows = ROWS + [{"trade_date": "2026-11-21", "buy_account": "22580",
                    "amount_usd": 500_000, "bonus_day": "每月 18 號"}]
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(rows, COLUMNS, MONEY)))
    ws = wb["每月 18 號"]
    assert [ws.cell(row=r, column=3).number_format for r in (2, 3)] == ["0.00", "0.00"]
    # 帳號那欄不是金額，不要被套上數字格式
    assert ws.cell(row=2, column=2).number_format == "General"


def test_csv_is_one_file_sorted_by_bonus_day():
    text = to_csv(ROWS, COLUMNS, MONEY).decode("utf-8-sig")
    lines = text.strip().splitlines()
    assert lines[0] == "紅利日,進場日期,買入帳號,金額(US$)"
    # 14 號那兩列排在 18 號前面
    assert lines[1].startswith("每月 14 號") and lines[3].startswith("每月 18 號")
    assert "100000.00" in text and "100000000000" not in text


def test_empty_export_still_has_headers():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx([], COLUMNS, MONEY)))
    assert wb.sheetnames == ["（無資料）"]
    assert [c.value for c in wb.active[1]] == ["進場日期", "買入帳號", "金額(US$)"]
    assert to_csv([], COLUMNS, MONEY).decode("utf-8-sig").strip() == "紅利日,進場日期,買入帳號,金額(US$)"


def test_csv_money_never_goes_through_float():
    """CSV 的進位要跟畫面一致。

    經過 float 的話 5000 micros 會變成 0.01，畫面上的 usd filter 是 0.00 ——
    同一筆錢兩個數字，而且只差一分錢，對帳時最難查。
    """
    rows = [{"trade_date": "2026-01-01", "buy_account": "1", "amount_usd": 5_000,
             "bonus_day": "出金"}]
    text = to_csv(rows, COLUMNS, MONEY).decode("utf-8-sig")
    from app.money import format_usd
    assert format_usd(5_000) in text
