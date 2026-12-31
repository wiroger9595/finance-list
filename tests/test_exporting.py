from __future__ import annotations

import io

import openpyxl
import pytest

from app.exporting import (
    Section, bonus_day_group, sections_to_csv, sections_to_xlsx, to_csv, to_xlsx,
)

COLUMNS = [("trade_date", "進場日期"), ("buy_account", "買入帳號"), ("amount_usd", "金額(US$)")]
MONEY = {"amount_usd"}
ROWS = [
    {"trade_date": "2026-12-21", "buy_account": "22168", "amount_usd": 100_000_000_000,
     "bonus_day_of_month": 14, "bonus_status": None},
    {"trade_date": "2026-11-13", "buy_account": "22501", "amount_usd": 20_000_000_000,
     "bonus_day_of_month": 14, "bonus_status": None},
    {"trade_date": "2026-11-20", "buy_account": "22579", "amount_usd": 50_000_000_000,
     "bonus_day_of_month": 18, "bonus_status": None},
]


@pytest.mark.parametrize("day,status,expected", [
    (14, None, "每月 14 號"),
    (5, None, "每月 05 號"),           # 補零，跟來源檔的寫法一致
    (None, "出金", "出金"),
    (None, "平倉", "平倉"),
    (None, "周年(已平倉)", "周年(已平倉)"),
    (None, None, "未分類"),
    (None, "", "未分類"),
])
def test_bonus_day_group_names_the_sheet(day, status, expected):
    assert bonus_day_group(day, status) == expected


def test_sheets_are_ordered_by_day_number_not_by_text():
    """補零之後 2 號排在 14 號前面。

    舊版拿字串分組，「每月 2 號」會被排到「每月 14 號」後面（字典序 '1' < '2'）。
    號數存成整數再補零印出來，順序就自然對了。
    """
    rows = [
        {"trade_date": "2026-01-02", "buy_account": "1", "amount_usd": 1,
         "bonus_day_of_month": 14, "bonus_status": None},
        {"trade_date": "2026-01-02", "buy_account": "2", "amount_usd": 1,
         "bonus_day_of_month": 2, "bonus_status": None},
    ]
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(rows, COLUMNS, MONEY)))
    assert wb.sheetnames == ["每月 02 號 non export", "每月 14 號 non export"]


def test_xlsx_splits_one_sheet_per_bonus_day():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(ROWS, COLUMNS, MONEY)))
    # 「每月 14 號」與「每月14 號」是同一天
    assert wb.sheetnames == ["每月 14 號 non export", "每月 18 號 non export"]
    assert wb["每月 14 號 non export"].max_row == 3      # 標題 + 2 列
    assert wb["每月 18 號 non export"].max_row == 2


def test_xlsx_writes_money_as_numbers_not_micros():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(ROWS, COLUMNS, MONEY)))
    ws = wb["每月 18 號 non export"]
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
                    "amount_usd": 500_000, "bonus_day_of_month": 18,
                    "bonus_status": None}]
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(rows, COLUMNS, MONEY)))
    ws = wb["每月 18 號 non export"]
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
             "bonus_day_of_month": None, "bonus_status": "出金"}]
    text = to_csv(rows, COLUMNS, MONEY).decode("utf-8-sig")
    from app.money import format_usd
    assert format_usd(5_000) in text


# --- 自由文字欄位不得變成收檔人 Excel 裡的公式 ---

INJECTION_COLUMNS = [("buy_account", "買入帳號"), ("remark", "附註"),
                     ("amount_usd", "金額(US$)")]


def _row_with_remark(remark: str) -> dict:
    return {"buy_account": "22168", "remark": remark, "amount_usd": 100_000_000,
            "bonus_day_of_month": 14, "bonus_status": None}


@pytest.mark.parametrize("payload", ["=HYPERLINK(\"http://x\",\"a\")", "+DDE(a)",
                                     "-1+2", "@SUM(A1)"])
def test_csv_does_not_hand_excel_a_formula(payload):
    """附註是自由文字，來源是 Eda 上傳的 xlsm —— 一格寫 =HYPERLINK(...) 很合理。

    to_csv 刻意加 BOM 給 Excel 開，所以收到檔的人一開就會執行它。
    """
    body = to_csv([_row_with_remark(payload)], INJECTION_COLUMNS, MONEY).decode("utf-8-sig")

    cell = body.splitlines()[1].split(",")[2]
    assert not cell.lstrip('"').startswith(("=", "+", "-", "@")), cell


def test_csv_does_not_hand_excel_a_formula_in_the_group_column(payload="=SUM(A1)"):
    """紅利日的分組名沒有號數時就是 bonus_status 原文 —— 一樣是來源檔的自由文字。"""
    row = {"buy_account": "22168", "remark": "補單", "amount_usd": 100_000_000,
           "bonus_day_of_month": None, "bonus_status": payload}
    body = to_csv([row], INJECTION_COLUMNS, MONEY).decode("utf-8-sig")

    cell = body.splitlines()[1].split(",")[0]
    assert not cell.lstrip('"').startswith(("=", "+", "-", "@")), cell


def test_csv_leaves_ordinary_text_alone():
    body = to_csv([_row_with_remark("補單")], INJECTION_COLUMNS, MONEY).decode("utf-8-sig")
    assert "補單" in body and "'補單" not in body


def test_xlsx_writes_a_formula_looking_remark_as_text():
    """openpyxl 看到 = 開頭的字串會寫成真的公式（<f>），不是字串。"""
    book = openpyxl.load_workbook(
        io.BytesIO(to_xlsx([_row_with_remark("=HYPERLINK(\"http://x\",\"a\")")],
                           INJECTION_COLUMNS, MONEY))
    )
    cell = book[book.sheetnames[0]].cell(row=2, column=2)
    assert cell.data_type == "s", "附註被當成公式寫出去了"


def test_xlsx_keeps_money_as_numbers():
    """金額要留成數字，收到檔的人得能直接加總 —— 防注入不能把它變成文字。"""
    book = openpyxl.load_workbook(
        io.BytesIO(to_xlsx([_row_with_remark("補單")], INJECTION_COLUMNS, MONEY))
    )
    assert book[book.sheetnames[0]].cell(row=2, column=3).value == 100.0


# ─── 工作表標註出過沒（2026-12-29）────────────────────────────────────────

def _row(account, *, day=14, status=None, exported=False):
    return {"trade_date": "2026-12-21", "buy_account": account, "amount_usd": 1,
            "bonus_day_of_month": day, "bonus_status": status, "exported": exported}


def test_a_mixed_bonus_day_splits_into_two_sheets():
    """同一個紅利日有出過的也有沒出過的 —— 開檔就要分得出哪些是新的錢。"""
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(
        [_row("1"), _row("2", exported=True), _row("3")], COLUMNS, MONEY
    )))
    assert wb.sheetnames == ["每月 14 號 non export", "每月 14 號 exported"]
    assert wb["每月 14 號 non export"].max_row == 3      # 標題 + 2 列
    assert wb["每月 14 號 exported"].max_row == 2


def test_unexported_comes_first():
    """這次真正要發的錢排前面。照字母排的話 exported 會跑到前面。"""
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(
        [_row("1", exported=True), _row("2")], COLUMNS, MONEY
    )))
    assert wb.sheetnames == ["每月 14 號 non export", "每月 14 號 exported"]


def test_a_bonus_day_that_is_not_mixed_stays_one_sheet():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(
        [_row("1"), _row("2"), _row("3", day=18, exported=True)], COLUMNS, MONEY
    )))
    assert wb.sheetnames == ["每月 14 號 non export", "每月 18 號 exported"]


def test_status_groups_are_annotated_too():
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(
        [_row("1", day=None, status="出金", exported=True)], COLUMNS, MONEY
    )))
    assert wb.sheetnames == ["出金 exported"]


def test_a_long_status_keeps_its_suffix_after_truncation():
    """工作表名稱上限 31 字。先截斷再加後綴的話後綴會被擠掉 —— 兩張表撞名，
    openpyxl 會自己改名，那比沒標還糟。"""
    long_status = "複利滾存結算已平倉轉入新單待確認金額與匯率尚未回覆暫記"   # 27 字，加後綴 38 > 31
    wb = openpyxl.load_workbook(io.BytesIO(to_xlsx(
        [_row("1", day=None, status=long_status),
         _row("2", day=None, status=long_status, exported=True)],
        COLUMNS, MONEY,
    )))
    assert len(wb.sheetnames) == 2
    assert all(len(name) <= 31 for name in wb.sheetnames)
    assert wb.sheetnames[0].endswith(" non export")
    assert wb.sheetnames[1].endswith(" exported")


def test_csv_carries_the_same_annotation():
    """CSV 沒有工作表，但第一欄本來就是分組名 —— 兩種格式讀起來要一致。"""
    text = to_csv([_row("1"), _row("2", exported=True)], COLUMNS, MONEY).decode("utf-8-sig")
    lines = text.splitlines()
    assert lines[1].startswith("每月 14 號 non export,")
    assert lines[2].startswith("每月 14 號 exported,")


# ── 分區匯出（週表「表格原樣匯出」）────────────────────────────────────
#
# 與上面那套按紅利日分組的不同：兩區的欄位本來就不一樣（紅利區沒有業績3%、
# 業績區沒有 MT 扣帳），所以欄位是一區一份，不是整份檔共用一份。

BONUS_COLUMNS = [("payout_date", "發放日"), ("buy_account", "買入帳號"),
                 ("bonus", "紅利(NT$)"), ("mt_debit", "MT扣帳(US$)")]
PERF3_COLUMNS = [("payout_date", "發放日"), ("buy_account", "買入帳號"),
                 ("bonus_3pct", "業績3%(NT$)")]
SECTION_MONEY = {"bonus", "mt_debit", "bonus_3pct"}


def _sections():
    return [
        Section("紅利", BONUS_COLUMNS, [
            {"payout_date": "2026-12-22", "buy_account": "22168",
             "bonus": 3_000_000_000, "mt_debit": 100_000_000},
        ]),
        Section("業績 3%", PERF3_COLUMNS, [
            {"payout_date": "2026-12-22", "buy_account": "22501",
             "bonus_3pct": 900_000_000},
        ]),
    ]


def test_xlsx_puts_each_section_on_its_own_sheet_with_its_own_columns():
    wb = openpyxl.load_workbook(io.BytesIO(sections_to_xlsx(_sections(), SECTION_MONEY)))
    assert wb.sheetnames == ["紅利", "業績 3%"]
    assert [c.value for c in wb["紅利"][1]] == ["發放日", "買入帳號", "紅利(NT$)", "MT扣帳(US$)"]
    assert [c.value for c in wb["業績 3%"][1]] == ["發放日", "買入帳號", "業績3%(NT$)"]


def test_csv_is_one_file_with_a_section_column_and_the_union_of_columns():
    """CSV 沒有工作表，兩區壓成一張表。

    欄位取聯集（不是只取共同的那幾欄）—— 只留交集的話紅利與業績3% 兩欄
    都不見了，而那正是要對帳的數字。某一區沒有的欄位留空。
    """
    lines = sections_to_csv(_sections(), SECTION_MONEY).decode("utf-8-sig").splitlines()
    assert lines[0] == "區,發放日,買入帳號,紅利(NT$),MT扣帳(US$),業績3%(NT$)"
    assert lines[1] == "紅利,2026-12-22,22168,3000.00,100.00,"
    assert lines[2] == "業績 3%,2026-12-22,22501,,,900.00"
