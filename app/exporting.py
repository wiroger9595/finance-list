"""把查詢結果輸出成 Excel 或 CSV。

純函式：輸入 list[dict] 與欄位定義，輸出 bytes。不碰 DB、不碰 FastAPI，
pytest 直接餵資料 —— 與 app/periods.py、app/contracts.py 同一個定位。

裡面有兩種分組，各自服務一張表：

- `to_xlsx` / `to_csv`（總表）依紅利日分工作表。總表本來就是「紅利日落在這週
  的合約」，實際出金也是按紅利日分天執行，所以一天一張表是它天生的分組方式。
- `sections_to_xlsx` / `sections_to_csv`（週表）依區分工作表，一區一組欄位。

兩種 CSV 都是單一檔案、最前面多一欄分組名 —— CSV 沒有工作表的概念。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from openpyxl import Workbook

from app.money import format_usd, from_micros

UNGROUPED = "未分類"
EMPTY_SHEET = "（無資料）"
BONUS_DAY_HEADER = "紅利日"

# 分組名稱的後綴：這一組的列出過沒。
#
# 匯出狀態是逐列記在 export_line 上的，而工作表是按紅利日分的 —— 同一個紅利日
# 一半出過、一半沒出過是常態。混在同一張表裡的話，收到檔的人要逐列比對才知道
# 哪些是這次真正要發的錢、哪些是重複的。所以同一個紅利日拆成兩張。
EXPORTED_SUFFIX = "exported"
UNEXPORTED_SUFFIX = "non export"

# Excel 工作表名稱不接受這些字元，且上限 31 字
_SHEET_FORBIDDEN = re.compile(r"[\[\]:*?/\\]")
SHEET_NAME_LIMIT = 31

# 金額一律兩位小數。Excel 預設的 General 會把 50000.0 印成 50000、0.5 印成 0.5，
# 同一欄上下兩列小數位不一樣，收到檔的人得自己對齊才看得出大小（需求第 8 節
# 「金額小數位等格式要固定」）。
MONEY_FORMAT = "0.00"


def bonus_day_group(day_of_month: object, status: object) -> str:
    """紅利日的分組名稱。兩個都空就歸「未分類」，不要讓它們消失。

    號數補零到兩位（`每月 05 號`），跟來源檔的寫法一致。補零還順便修掉一個舊
    毛病：以前拿字串分組，排序是字典序，「每月 2 號」會被排到「每月 14 號」後面。
    """
    if day_of_month is not None:
        return f"每月 {int(day_of_month):02d} 號"
    text = "" if status is None else str(status).strip()
    return text or UNGROUPED


def _suffix(exported: bool) -> str:
    return EXPORTED_SUFFIX if exported else UNEXPORTED_SUFFIX


def _group_name(base: str, exported: bool) -> str:
    return f"{base} {_suffix(exported)}"


def _sheet_title(base: str, exported: bool) -> str:
    """工作表名稱。長的分組名要截斷，但後綴一定留著。

    先截斷再加後綴的話，長狀態（例如「複利滾存結算已平倉轉入新單…」）會把後綴
    擠掉 —— 同一個紅利日的兩張表就會撞名，openpyxl 會自己在後面補流水號。
    那比沒標還糟：看起來像標了，其實標錯。
    """
    suffix = f" {_suffix(exported)}"
    cleaned = _SHEET_FORBIDDEN.sub("_", base) or UNGROUPED
    return cleaned[: SHEET_NAME_LIMIT - len(suffix)] + suffix


# Excel 開 CSV 時會把這些開頭的格子當公式算。來源檔是 Eda 的 xlsm，一格寫
# =HYPERLINK(...) 或 +DDE(...) 完全合理 —— 而 remark / receipt_note / client_name
# 是原樣帶出去的自由文字，收到檔的人一開就執行了。
_FORMULA_LEAD = ("=", "+", "-", "@", "\t", "\r")


def _formula_like(value: Any) -> bool:
    return isinstance(value, str) and value.startswith(_FORMULA_LEAD)


def _display(value: Any, key: str, money_fields: set[str]) -> Any:
    if value is None:
        return None
    if key in money_fields:
        # 還原成元，而且留成數字 —— 收到檔的人要能直接加總
        return float(from_micros(value))
    return value


def _grouped(
    rows: Iterable[dict[str, Any]],
) -> dict[tuple[str, bool], list[dict[str, Any]]]:
    """分組鍵是（紅利日, 出過沒）。

    排序直接吃這個 tuple：同一個紅利日 False 排在 True 前面，也就是沒出過的
    在前。那是這次真正要發的錢，應該先看到 —— 照組名的字串排的話
    「exported」會跑到「non export」前面。
    """
    groups: dict[tuple[str, bool], list[dict[str, Any]]] = {}
    for row in rows:
        base = bonus_day_group(row.get("bonus_day_of_month"), row.get("bonus_status"))
        groups.setdefault((base, bool(row.get("exported"))), []).append(row)
    return dict(sorted(groups.items()))


def _write_sheet(
    wb: Workbook,
    title: str,
    columns: Sequence[tuple[str, str]],
    rows: Iterable[dict[str, Any]],
    money_fields: set[str],
) -> None:
    """一張工作表。兩種分組方式共用這一段 —— 金額格式與公式防護分成兩份的話，
    改一邊忘了另一邊，另一種檔的附註就會被 Excel 當公式執行。"""
    ws = wb.create_sheet(title)
    # 欄位定義每張表只有一份，欄號先算好，不要每列重算一次
    money_columns = [i for i, (key, _) in enumerate(columns, start=1) if key in money_fields]
    ws.append([label for _, label in columns])
    for row in rows:
        values = [_display(row.get(key), key, money_fields) for key, _ in columns]
        ws.append(values)
        for column_index in money_columns:
            ws.cell(row=ws.max_row, column=column_index).number_format = MONEY_FORMAT
        # openpyxl 看到 '=' 開頭的字串會寫成真的公式（<f>…</f>）。壓成字串型別
        # 而不是在前面補一撇：xlsx 不像 CSV 那樣把開頭的撇號當格式標記，補下去
        # 就是在附註裡真的多一個字元。'+' '-' '@' 開頭 openpyxl 本來就寫成
        # inlineStr，不必動。
        for index, value in enumerate(values, start=1):
            if isinstance(value, str) and value.startswith("="):
                ws.cell(row=ws.max_row, column=index).data_type = "s"


def to_xlsx(
    rows: Sequence[dict[str, Any]],
    columns: Sequence[tuple[str, str]],
    money_fields: set[str],
) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    groups = _grouped(rows)
    if not groups:
        # 一列都沒有時不標出過沒 —— 沒有資料就沒有「這些列出過」這回事
        wb.create_sheet(EMPTY_SHEET).append([label for _, label in columns])
    for (base, exported), items in groups.items():
        _write_sheet(wb, _sheet_title(base, exported), columns, items, money_fields)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _csv_cell(raw: Any, key: str, money_fields: set[str]) -> str:
    """CSV 的一格。金額走 format_usd（Decimal）而不是 f"{float:.2f}" —— 經過
    float 的話 0.005 元會進成 0.01，跟畫面上的數字差一分錢。"""
    if key in money_fields:
        return "" if raw is None else format_usd(raw)
    value = _display(raw, key, money_fields)
    if _formula_like(value):
        # 前面補一撇：Excel 把它當「這格是文字」的標記，不顯示出來。
        # 砍掉開頭或整格清空會讓附註無聲變樣 —— 那是對帳要看的字
        value = f"'{value}"
    return "" if value is None else value


def to_csv(
    rows: Sequence[dict[str, Any]],
    columns: Sequence[tuple[str, str]],
    money_fields: set[str],
) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([BONUS_DAY_HEADER] + [label for _, label in columns])
    for (base, exported), items in _grouped(rows).items():
        name = _group_name(base, exported)
        for row in items:
            values = [_csv_cell(row.get(key), key, money_fields) for key, _ in columns]
            # 分組名沒有號數時就是 bonus_status 原文，跟附註一樣是來源檔的自由文字
            writer.writerow([f"'{name}" if _formula_like(name) else name] + values)
    return _csv_bytes(buf)


def _csv_bytes(buf: io.StringIO) -> bytes:
    """utf-8-sig：Excel 開 CSV 不加 BOM 會把中文變亂碼。

    注意這是「給人用 Excel 開」的匯出；上傳 CRM 的批次出入金 CSV 規定是
    UTF-8 不帶 BOM（需求第 6 節），那一份在 app/crm.py 自己有一個 to_csv，
    不能重用這裡的。
    """
    return buf.getvalue().encode("utf-8-sig")


# ── 分區匯出（週表「表格原樣匯出」）────────────────────────────────────
#
# 上面那套按紅利日分組的前提是「整份檔共用同一組欄位」。週表不是：紅利區有
# MT 扣帳沒有業績3%，業績區反過來，所以欄位是一區一份。硬塞進 to_xlsx 的話
# 兩區就得用聯集欄位，每一區都有一半的格子永遠是空的 —— 而那正是畫面上刻意
# 分成兩張表要避免的事。
#
# 金額格式、公式防護、BOM 都走上面同一套（_write_sheet、_csv_cell）：那幾件
# 事分成兩份實作，改一邊忘了另一邊只會在收到檔的人打開時才發現。

SECTION_HEADER = "區"


@dataclass(frozen=True)
class Section:
    """匯出檔裡的一塊：名稱、自己的欄位、自己的列。

    xlsx 一塊一張工作表；CSV 沒有工作表，壓成單一檔案並在最前面多一欄「區」。
    """

    name: str
    columns: Sequence[tuple[str, str]]
    rows: Sequence[dict[str, Any]]


def sections_to_xlsx(sections: Sequence[Section], money_fields: set[str]) -> bytes:
    wb = Workbook()
    wb.remove(wb.active)
    if not sections:
        wb.create_sheet(EMPTY_SHEET)
    for section in sections:
        _write_sheet(wb, _sheet_name(section.name), section.columns, section.rows,
                     money_fields)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _sheet_name(name: str) -> str:
    """工作表名稱。區名是程式給的常數（「紅利」「業績 3%」），不會太長也不會
    帶禁用字元 —— 但清理照做，區名哪天改成來源檔的文字時不會變成無聲的撞名。"""
    return (_SHEET_FORBIDDEN.sub("_", name) or UNGROUPED)[:SHEET_NAME_LIMIT]


def _union_columns(sections: Sequence[Section]) -> list[tuple[str, str]]:
    """兩區欄位的聯集，照出現順序。

    取聯集而不是交集：交集會把紅利與業績3% 兩欄一起丟掉，而那正是對帳要看的
    數字。同一個 key 在兩區的表頭可能不一樣（匯率在紅利區是「匯率／係數」），
    先出現的那個贏 —— 同一欄印兩次會讓兩區的值落在不同欄。
    """
    seen: dict[str, str] = {}
    for section in sections:
        for key, label in section.columns:
            seen.setdefault(key, label)
    return list(seen.items())


def sections_to_csv(sections: Sequence[Section], money_fields: set[str]) -> bytes:
    columns = _union_columns(sections)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([SECTION_HEADER] + [label for _, label in columns])
    for section in sections:
        # 這一區沒有的欄位留空，不是填 0 —— 0 看起來像真的算出來是零
        keys = {key for key, _ in section.columns}
        name = f"'{section.name}" if _formula_like(section.name) else section.name
        for row in section.rows:
            writer.writerow([name] + [
                _csv_cell(row.get(key), key, money_fields) if key in keys else ""
                for key, _ in columns
            ])
    return _csv_bytes(buf)
