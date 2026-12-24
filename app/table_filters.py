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


def _column(models: Any, name: str):
    """欄位可能分屬兩個 model（週表的畫面同時有發放與合約的欄位）。"""
    for model in (models if isinstance(models, (tuple, list)) else (models,)):
        if hasattr(model, name):
            return getattr(model, name)
    raise AttributeError(f"找不到欄位 {name}")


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
            if field.kind == "number_range":
                # 匯率存的是 Decimal 原文字串，直接比會變成字典序："9" > "31.74"
                column = cast(column, Numeric)
            # 區間含端點
            if (low := values.get(low_key)) is not None:
                stmt = stmt.where(column >= low)
            if (high := values.get(high_key)) is not None:
                stmt = stmt.where(column <= high)
    return stmt
