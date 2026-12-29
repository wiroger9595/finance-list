"""表格的條件篩選：欄位定義 → 解析使用者輸入 → 組成 SQL 條件。

篩選只有這一份實作。前端的即時篩選是把條件送回來重畫表格，不是自己再寫一套
比對邏輯 —— 兩份實作遲早會不一致，而「畫面跟匯出對不起來」是最難發現的錯。

壞輸入不吃掉也不整頁爆掉：該條件不套用，其他條件照常生效，並把錯誤回報給
呼叫端顯示在欄位旁邊。沒生效一定要講出來，否則使用者會以為自己篩過了。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from sqlalchemy import Numeric, cast, or_

from app.money import MoneyError, to_micros

# 區間型欄位用 .from/.to（日期）與 .min/.max（數值），與既有 spec 的 query string 契約一致
RANGE_SUFFIXES = {"date_range": ("from", "to"), "money_range": ("min", "max"),
                  "number_range": ("min", "max")}


@dataclass(frozen=True)
class FilterField:
    name: str
    label: str
    # text | date_range | money_range | number_range | select | custom
    # custom = 條件由呼叫端自己組（例如「這個金額欄出過沒」要 join 另一張表），
    # 這裡只負責把控制項畫出來、把值解析出來
    kind: str
    columns: tuple[str, ...]   # 要比對 model 的哪些欄位；text 可以指定多個
    # 固定選項 (值, 顯示文字)。有給的話畫面就渲染成下拉，不必去 options 裡撈
    choices: tuple[tuple[str, str], ...] = ()


def _parse_one(kind: str, raw: str) -> Any:
    text = raw.strip()
    if not text:
        return None
    if kind == "date_range":
        return date.fromisoformat(text)          # ValueError
    if kind == "money_range":
        return to_micros(text)                   # MoneyError
    if kind == "number_range":
        return Decimal(text)                     # InvalidOperation
    return text


def parse_values(
    fields: list[FilterField], raw: Mapping[str, str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """把 query string 轉成型別正確的值。回傳 (值, 每個壞欄位的錯誤訊息)。"""
    values: dict[str, Any] = {}
    errors: dict[str, str] = {}
    for field in fields:
        keys = (
            [f"{field.name}.{s}" for s in RANGE_SUFFIXES[field.kind]]
            if field.kind in RANGE_SUFFIXES
            else [field.name]
        )
        for key in keys:
            try:
                parsed = _parse_one(field.kind, raw.get(key, ""))
            except (ValueError, InvalidOperation, MoneyError) as exc:
                errors[key] = _message(field, exc)
                continue
            if parsed is not None:
                values[key] = parsed
    return values, errors


def _message(field: FilterField, exc: Exception) -> str:
    if field.kind == "date_range":
        return "日期格式要像 2026-12-21"
    if field.kind == "money_range":
        return str(exc) if isinstance(exc, MoneyError) else "金額要是數字"
    return "要是數字"


def _not_a_number(column):
    """這一格存的不是數字 —— 區間條件對它沒有意義，不要假裝有。

    匯率欄存的是 Decimal 原文字串，而總表列 86 是 'HKD7.83651'：那是 Eda 標記
    「這列要人工指定匯率」的寫法（見 mapper 的 decimal_text）。SQLite 的
    CAST('HKD7.83651' AS NUMERIC) 回 0 而且不報錯，於是「匯率 ≤ 35」把它當 0
    收進來、「匯率 ≥ 30」又把它濾掉 —— 同一列在兩個方向各錯一次。

    選擇讓它永遠留在結果裡而不是永遠濾掉：這一列正是最需要人盯著的那一列，
    在篩選過的畫面上無聲消失，比出現在區間外更糟。
    """
    return column.is_not(None) & column.op("GLOB")("*[A-Za-z]*")


def _or_escape(condition, escape_hatch):
    return condition if escape_hatch is None else or_(condition, escape_hatch)


def _column(models: Any, name: str):
    """欄位可能分屬兩個 model（週表的畫面同時有發放與合約的欄位）。"""
    for model in (models if isinstance(models, (tuple, list)) else (models,)):
        if hasattr(model, name):
            return getattr(model, name)
    raise AttributeError(f"找不到欄位 {name}")


def _value_of(row: Any, name: str) -> Any:
    """列上那一格的值。巢狀物件也找得到（週表的列把合約掛在 .contract 上）。"""
    if hasattr(row, name):
        return getattr(row, name)
    nested = getattr(row, "contract", None)
    return getattr(nested, name, None) if nested is not None else None


def _as_number(value: Any) -> Decimal | None:
    """數字區間要比的值。不是數字就回 None —— 由呼叫端決定怎麼辦。"""
    if value is None:
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def filter_rows(
    rows: list[Any], fields: list[FilterField], values: Mapping[str, Any]
) -> list[Any]:
    """apply_filters 的記憶體版：同一份欄位定義，改成在 Python 這邊比。

    週表在還沒產生快照時顯示的是從總表現算的列，那些列不在資料庫裡，套不上
    SQL 的 WHERE。本模組開頭那句「兩份實作遲早會不一致」擋不掉有兩條路徑這
    件事 —— 能擋的是讓它們讀同一份定義（FilterField），再用一個「兩邊答案
    必須一樣」的測試釘住（見 test_table_filters）。

    行為要逐條對齊 apply_filters，包括 _not_a_number 那個逃生口。
    """

    def keep(row: Any) -> bool:
        for field in fields:
            if field.kind == "custom":
                continue
            cells = [_value_of(row, c) for c in field.columns]
            if field.kind == "text":
                needle = values.get(field.name)
                if needle is not None and not any(
                    cell is not None and needle in str(cell) for cell in cells
                ):
                    return False
            elif field.kind == "select":
                wanted = values.get(field.name)
                # SQL 那邊是 column == value，而 query string 進來一律是字串；
                # 號數那一欄存的是 int，不轉就永遠對不上
                if wanted is not None and str(cells[0]) != str(wanted):
                    return False
            else:
                low_key, high_key = (f"{field.name}.{s}" for s in RANGE_SUFFIXES[field.kind])
                cell = cells[0]
                if field.kind == "number_range":
                    number = _as_number(cell)
                    if number is None:
                        # 不是數字的值略過整個區間條件，不是算成某個數字。
                        # 與 SQL 那側的 _not_a_number 同一個決定，理由見它的說明
                        continue
                    cell = number
                if cell is None:
                    # SQL 拿 NULL 比大小一律不成立，這裡要跟著
                    if values.get(low_key) is not None or values.get(high_key) is not None:
                        return False
                    continue
                if (low := values.get(low_key)) is not None and cell < low:
                    return False
                if (high := values.get(high_key)) is not None and cell > high:
                    return False
        return True

    return [row for row in rows if keep(row)]


def apply_filters(stmt, fields: list[FilterField], values: Mapping[str, Any], models) -> Any:
    for field in fields:
        if field.kind == "custom":
            continue
        columns = [_column(models, c) for c in field.columns]
        if field.kind == "text":
            value = values.get(field.name)
            if value is not None:
                like = f"%{value}%"
                stmt = stmt.where(or_(*[c.like(like) for c in columns]))
        elif field.kind == "select":
            value = values.get(field.name)
            if value is not None:
                stmt = stmt.where(columns[0] == value)
        else:
            low_key, high_key = (f"{field.name}.{s}" for s in RANGE_SUFFIXES[field.kind])
            column = columns[0]
            # 不是數字的值要略過整個區間條件，不是算成某個數字。見 _not_a_number
            escape_hatch = None
            if field.kind == "number_range":
                # 匯率存的是 Decimal 原文字串，直接比會變成字典序："9" > "31.74"
                escape_hatch = _not_a_number(column)
                column = cast(column, Numeric)
            # 區間含端點
            if (low := values.get(low_key)) is not None:
                stmt = stmt.where(_or_escape(column >= low, escape_hatch))
            if (high := values.get(high_key)) is not None:
                stmt = stmt.where(_or_escape(column <= high, escape_hatch))
    return stmt
