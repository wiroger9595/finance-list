from __future__ import annotations

import io

import pytest
from openpyxl import Workbook

from app.importing.parser import (
    ParserError,
    _cell_to_text,
    parse_csv,
    parse_file,
    parse_xlsx,
    resolve_sheet,
)


def csv_bytes(text, encoding="utf-8"):
    return text.encode(encoding)


def test_csv_keeps_row_numbers_of_the_original_file():
    data = csv_bytes("客戶,金額\nalice,100\nbob,200\n")
    result = parse_csv(data)
    assert result.columns == ["客戶", "金額"]
    # 第一列是標題，所以資料從第 2 列開始 —— 錯誤訊息要能對上使用者看到的列號
    assert [r.row_number for r in result.rows] == [2, 3]
    assert result.rows[0].values == {"客戶": "alice", "金額": "100"}


def test_blank_rows_are_skipped_but_counted():
    data = csv_bytes("客戶,金額\nalice,100\n,\n\nbob,200\n")
    result = parse_csv(data)
    assert len(result.rows) == 2
    assert result.blank_rows_skipped == 2


def test_cp950_file_is_readable():
    # Eda 若從繁中 Windows 匯出，常見是 cp950 而不是 UTF-8
    data = csv_bytes("客戶,金額\n王小明,100\n", encoding="cp950")
    result = parse_csv(data)
    assert result.rows[0].values["客戶"] == "王小明"


def test_duplicate_headers_get_suffixes():
    """重複欄名不再整檔擋掉，改成機械式去歧義。

    W 專案範本就是兩個「帳 號」（左買入右賣出），擋掉等於這類檔案永遠進不來。
    """
    data = csv_bytes("日期,帳 號,帳 號,金額\n2026-01-01,111,222,100\n")
    result = parse_csv(data)
    assert result.columns == ["日期", "帳 號A", "帳 號B", "金額"]
    assert result.rows[0].values["帳 號A"] == "111"
    assert result.rows[0].values["帳 號B"] == "222"


def test_unique_headers_are_left_alone():
    data = csv_bytes("客戶,金額\nalice,100\n")
    assert parse_csv(data).columns == ["客戶", "金額"]


def test_three_or_more_same_name():
    data = csv_bytes("a,a,a\n1,2,3\n")
    assert parse_csv(data).columns == ["aA", "aB", "aC"]


def test_more_than_26_same_name_switches_to_numbers():
    """字母用完整組改序號，不混用 —— A…Z 之後接 AA 沒人記得住。"""
    headers = ",".join(["x"] * 27)
    result = parse_csv(csv_bytes(f"{headers}\n" + ",".join("1" * 27) + "\n"))
    assert result.columns[0] == "x1"
    assert result.columns[26] == "x27"
    assert "xA" not in result.columns


def test_empty_header_row_is_rejected():
    data = csv_bytes(",,\n1,2,3\n")
    with pytest.raises(ParserError, match="標題列"):
        parse_csv(data)


def xlsx_bytes(rows, sheet="Sheet1"):
    wb = Workbook()
    wb.active.title = sheet
    for row in rows:
        wb.active.append(row)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_cell_to_text_converts_floats_without_inventing_digits():
    # openpyxl 讀數字一定是 int/float。Decimal(repr(x)) 取最短往返表示，
    # 不會變成 100.50000000000001 這種 str(Decimal(float)) 的結果。
    assert _cell_to_text(100.50) == "100.5"
    assert _cell_to_text(0.1 + 0.2) == "0.30000000000000004"
    assert _cell_to_text(1e-7) == "0.0000001"


def test_xlsx_numbers_round_trip_as_user_sees_them():
    # xlsx 本身只保留 15 位有效數字，所以存進去再讀出來就是使用者在 Excel
    # 裡看到的那個數 —— 金額欄不會帶著 double 的尾巴進到下游
    data = xlsx_bytes([["客戶", "金額"], ["alice", 100.50], ["bob", 0.1 + 0.2]])
    result = parse_xlsx(data)
    assert result.rows[0].values["金額"] == "100.5"
    assert result.rows[1].values["金額"] == "0.3"


def test_xlsx_missing_sheet_names_what_is_available():
    data = xlsx_bytes([["a"], [1]], sheet="資料")
    with pytest.raises(ParserError, match="資料"):
        parse_xlsx(data, sheet_name="不存在")


def test_header_row_offset():
    data = xlsx_bytes([["報表標題", None], ["客戶", "金額"], ["alice", 1]])
    result = parse_file(data, "xlsx", None, header_row=2)
    assert result.columns == ["客戶", "金額"]
    assert result.rows[0].row_number == 3


# ── 1.3 resolve_sheet ────────────────────────────────────────────────
SHEETS = ["總表", "20261205-20261211", "20261212-20261218"]


def test_resolve_sheet_by_name():
    assert resolve_sheet(SHEETS, "總表", None) == "總表"


def test_resolve_sheet_name_missing_lists_what_is_there():
    with pytest.raises(ParserError, match="找不到工作表") as exc:
        resolve_sheet(SHEETS, "不存在", None)
    # 訊息要列出實際有哪些表，否則使用者只能猜
    assert "總表" in str(exc.value)


def test_resolve_sheet_by_index():
    # -1 = 最後一張：W 專案週表名稱每週變，但位置固定
    assert resolve_sheet(SHEETS, None, -1) == "20261212-20261218"
    assert resolve_sheet(SHEETS, None, 0) == "總表"


def test_resolve_sheet_index_out_of_range():
    with pytest.raises(ParserError, match="超出範圍"):
        resolve_sheet(SHEETS, None, 9)


def test_resolve_sheet_name_wins_over_index():
    assert resolve_sheet(SHEETS, "總表", -1) == "總表"


def test_resolve_sheet_defaults_to_first():
    assert resolve_sheet(SHEETS, None, None) == "總表"


# ── 1.5 截斷偵測 ─────────────────────────────────────────────────────
def test_cells_beyond_headers_are_counted_not_silently_dropped():
    """標題列設錯時，多出來的儲存格以前會無聲消失，解析還回報成功。"""
    data = csv_bytes("A,B\n1,2,3,4\n")
    result = parse_csv(data)
    assert result.cells_dropped == 2
    assert result.rows[0].values == {"A": "1", "B": "2"}


def test_trailing_blank_cells_are_not_counted_as_dropped():
    """Excel 尾端拖著空欄是常態，算進去會天天誤報。"""
    data = csv_bytes("A,B\n1,2,,\n")
    assert parse_csv(data).cells_dropped == 0


def test_correct_header_row_drops_nothing():
    data = csv_bytes("A,B\n1,2\n3,4\n")
    assert parse_csv(data).cells_dropped == 0


def test_misread_header_row_is_loud_not_silent():
    """標題列設錯時要大聲，不能回報成功卻丟掉大半欄位。

    結構仿 W 專案範本的總表：第 1 列是標題文字、第 2 列是合計、真正的欄名在
    第 3 列。不用真檔當 fixture 是因為那份檔有客戶姓名與金額，不該進版控；
    這裡複製的是「標題列不在第一列」這個結構，與資料無關。
    """
    rows = [
        [None, None, "套息 W 專案 2026 年12 月"],
        [None, None, None, "合 計", 375000],
        ["日 期", "帳 號", "帳 號", "姓 名", "金額(US$)"],
        ["2026-12-21", 22168, 22169, "素", -100000],
        ["2026-12-10", 22506, 22507, "涼2", 40000],
    ]
    data = xlsx_bytes(rows)

    wrong = parse_xlsx(data, header_row=1)
    assert wrong.cells_dropped > 0, "標題列設錯卻沒有任何警訊，等於安靜吃掉資料"

    right = parse_xlsx(data, header_row=3)
    assert right.cells_dropped == 0, "正確設定不該誤報"
    assert right.columns == ["日 期", "帳 號A", "帳 號B", "姓 名", "金額(US$)"]
    assert len(right.rows) == 2


def test_xlsm_parses_through_the_same_path():
    """xlsm 是帶巨集的 xlsx，結構相同，走同一條解析路徑。"""
    data = xlsx_bytes([["A", "B"], [1, 2]])
    assert parse_file(data, "xlsm", None, 1).columns == ["A", "B"]


def test_sheet_index_picks_the_last_sheet():
    from openpyxl import Workbook

    wb = Workbook()
    wb.active.title = "總表"
    wb.active.append(["X"])
    ws = wb.create_sheet("20261212-20261218")
    ws.append(["日 期", "MT扣帳"])
    ws.append(["2026-12-12", 600])
    buf = io.BytesIO()
    wb.save(buf)

    result = parse_file(buf.getvalue(), "xlsm", None, 1, -1)
    assert result.columns == ["日 期", "MT扣帳"]


def test_trailing_unnamed_columns_that_hold_data_are_kept():
    """欄名列只寫到一半、後面幾欄有資料沒欄名 —— 總表的合約帳號就是這樣。

    砍掉的話那幾欄在對照頁上連選都選不到，整欄無聲消失。
    """
    rows = [
        ["日 期", "帳 號", "姓 名"],
        ["2026-12-21", 22168, "素", "WV 1392"],
        ["2026-12-10", 22506, "涼2", "WI 1043"],
    ]
    result = parse_xlsx(xlsx_bytes(rows), header_row=1)

    assert result.columns == ["日 期", "帳 號", "姓 名", "(未命名欄位 4)"]
    assert result.rows[0].values["(未命名欄位 4)"] == "WV 1392"
    assert result.cells_dropped == 0


def test_trailing_unnamed_columns_without_data_stay_out():
    """Excel 尾端拖著空欄是常態。全部留下來的話對照頁會多出一排選不到的欄位。"""
    rows = [
        ["日 期", "姓 名", None, None],
        ["2026-12-21", "素", None, None],
    ]
    assert parse_xlsx(xlsx_bytes(rows), header_row=1).columns == ["日 期", "姓 名"]
