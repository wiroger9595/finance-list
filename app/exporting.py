"""把查詢結果輸出成 Excel 或 CSV。

純函式：輸入 list[dict] 與欄位定義，輸出 bytes。不碰 DB、不碰 FastAPI，
pytest 直接餵資料 —— 與 app/periods.py、app/contracts.py 同一個定位。

Excel 依紅利日分工作表：週表本來就是「紅利日落在這週的合約」，實際出金也是
按紅利日分天執行，所以一天一張表是它天生的分組方式。CSV 沒有工作表的概念，
改成單一檔案、依紅利日排序並多一個紅利日欄位。
"""

from __future__ import annotations

import csv
import io
import re
from typing import Any, Iterable, Sequence

from openpyxl import Workbook

from app.money import format_usd, from_micros

UNGROUPED = "未分類"
EMPTY_SHEET = "（無資料）"
BONUS_DAY_HEADER = "紅利日"

# 原檔的紅利日格式不一致：「每月 14 號」與「每月14 號」並存。不統一的話
# 同一天會被分成兩張工作表，收到檔的人要自己合併。
_BONUS_DAY_DIGITS = re.compile(r"^每月\s*(\d+)\s*號$")
# Excel 工作表名稱不接受這些字元，且上限 31 字
_SHEET_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")

# 金額一律兩位小數。Excel 預設的 General 會把 50000.0 印成 50000、0.5 印成 0.5，
# 同一欄上下兩列小數位不一樣，收到檔的人得自己對齊才看得出大小（需求第 8 節
# 「金額小數位等格式要固定」）。
MONEY_FORMAT = "0.00"


def bonus_day_group(raw: object) -> str:
    """紅利日的分組名稱。空值歸「未分類」，不要讓它們消失。"""
    text = "" if raw is None else str(raw).strip()
    if not text:
        return UNGROUPED
    matched = _BONUS_DAY_DIGITS.match(text)
    return f"每月 {matched.group(1)} 號" if matched else text


def _sheet_title(name: str) -> str:
    return _SHEET_FORBIDDEN.sub("_", name)[:31] or UNGROUPED


def _display(value: Any, key: str, money_fields: set[str]) -> Any:
    if value is None:
        return None
    if key in money_fields:
        # 還原成元，而且留成數字 —— 收到檔的人要能直接加總
        return float(from_micros(value))
    return value


def _grouped(rows: Iterable[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        groups.setdefault(bonus_day_group(row.get("bonus_day")), []).append(row)
    return dict(sorted(groups.items()))


def to_xlsx(
    rows: Sequence[dict[str, Any]],
    columns: Sequence[tuple[str, str]],
    money_fields: set[str],
) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    groups = _grouped(rows) or {EMPTY_SHEET: []}
    # 欄位定義每份報表只有一份，欄號先算好，不要每列重算一次
    money_columns = [i for i, (key, _) in enumerate(columns, start=1) if key in money_fields]
    for name, items in groups.items():
        ws = wb.create_sheet(_sheet_title(name))
        ws.append([label for _, label in columns])
        for row in items:
            ws.append([_display(row.get(key), key, money_fields) for key, _ in columns])
            for column_index in money_columns:
                ws.cell(row=ws.max_row, column=column_index).number_format = MONEY_FORMAT
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def to_csv(
    rows: Sequence[dict[str, Any]],
    columns: Sequence[tuple[str, str]],
    money_fields: set[str],
) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([BONUS_DAY_HEADER] + [label for _, label in columns])
    for name, items in _grouped(rows).items():
        for row in items:
            values = []
            for key, _ in columns:
                raw = row.get(key)
                if key in money_fields:
                    # 走 format_usd（Decimal）而不是 f"{float:.2f}" —— 經過 float
                    # 的話 0.005 元會進成 0.01，跟畫面上的數字差一分錢
                    values.append("" if raw is None else format_usd(raw))
                else:
                    value = _display(raw, key, money_fields)
                    values.append("" if value is None else value)
            writer.writerow([name] + values)
    # utf-8-sig：Excel 開 CSV 不加 BOM 會把中文變亂碼。
    # 注意這是「給人用 Excel 開」的匯出；上傳 CRM 的批次出入金 CSV 規定是
    # UTF-8 不帶 BOM（需求第 6 節），Phase 6 要另外寫，不能重用這個函式。
    return buf.getvalue().encode("utf-8-sig")
