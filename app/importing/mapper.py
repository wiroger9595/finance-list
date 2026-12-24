"""依 field_mapping 設定，把 parser 吐出的文字列轉成正規化欄位。

轉換規則全部來自資料庫設定，所以 Eda 換欄名、換日期格式時只要改設定，
計算邏輯一行都不用動（需求第 4 節最後一條）。

日期格式刻意不自動猜：03/04/2026 到底是 3 月 4 日還是 4 月 3 日，猜錯會讓
整個期間切分錯掉而且不會報錯。要用非 ISO 格式就在 transform 寫明，
例如 date:%d/%m/%Y。
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from app.money import MoneyError, to_micros_rounded

ISO_DATE_FORMATS = ("%Y-%m-%d", "%Y/%m/%d", "%Y%m%d")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

TRANSFORMS = ("text", "money", "decimal", "int", "date", "datetime", "email", "account_no", "bool")


class MappingError(Exception):
    """單一儲存格轉換失敗。訊息要能直接貼給使用者看。"""

    def __init__(self, column: str, reason: str) -> None:
        super().__init__(reason)
        self.column = column
        self.reason = reason


@dataclass(frozen=True)
class MappingRule:
    source_column: str
    target_field: str
    transform: str = "text"
    required: bool = False


@dataclass
class MappedRow:
    row_number: int
    normalized: dict[str, Any] = field(default_factory=dict)
    errors: list[MappingError] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


def missing_columns(rules: list[MappingRule], columns: list[str]) -> list[str]:
    """設定裡有、但檔案裡沒有的欄位。

    這是整個檔案的問題，要在預覽階段就擋下來，不要讓使用者逐列看到同一個錯。
    """
    present = set(columns)
    return [r.source_column for r in rules if r.source_column not in present]


def build_snapshot(mappings: Sequence[Any], pairs: dict[str, str | None]) -> list[dict[str, Any]]:
    """把「內部欄位 → 來源欄名」的決定，連同 profile 的型別設定凍成一份快照。

    transform / required / display_name 一律從 mappings 取，不從 pairs 取 ——
    對照畫面只改配對，型別是跟著內部欄位走的，這裡是那條規則的落點。
    """
    return [
        {
            "target_field": m.target_field,
            "source_column": pairs.get(m.target_field),
            "transform": m.transform,
            "required": bool(m.required),
            "display_name": m.display_name,
        }
        for m in mappings
    ]


def rules_from_snapshot(snapshot: Sequence[dict[str, Any]]) -> list[MappingRule]:
    """快照轉成 map_row 吃的 rule。沒對到來源的欄位不產生 rule。"""
    return [
        MappingRule(
            source_column=row["source_column"],
            target_field=row["target_field"],
            transform=row.get("transform") or "text",
            required=bool(row.get("required")),
        )
        for row in snapshot
        if row.get("source_column")
    ]


def validate_pairs(
    mappings: Sequence[Any], pairs: dict[str, str | None], columns: Sequence[str]
) -> list[str]:
    """對照送出時的檢查，回傳給人看的問題清單（空的 = 可以繼續）。

    回清單而不是丟例外：一次把問題講完，使用者才能一輪改完。
    """
    from app.contracts import IDENTITY_FIELDS

    problems: list[str] = []
    known = {m.target_field for m in mappings}
    present = set(columns)

    for field_name in IDENTITY_FIELDS:
        if field_name in known and not pairs.get(field_name):
            problems.append(
                f"「{field_name}」是合約身分欄位，沒有對到來源欄位的話這批每一列都無法識別，"
                "請指定它要從哪一欄讀。"
            )

    used: dict[str, str] = {}
    for target, source in pairs.items():
        if not source:
            continue
        if source not in present:
            problems.append(
                f"來源欄位「{source}」不在這個檔案裡。檔案實際欄位："
                + "、".join(columns)
            )
            continue
        if source in used:
            problems.append(
                f"來源欄位「{source}」同時對到「{used[source]}」與「{target}」，"
                "兩欄會讀到一樣的值，請改掉其中一個。"
            )
        else:
            used[source] = target

    return problems


def _as_date(text: str, fmt: str | None, column: str, with_time: bool) -> str:
    formats = (fmt,) if fmt else ISO_DATE_FORMATS
    candidate = text.strip()
    for f in formats:
        try:
            parsed = datetime.strptime(candidate, f)
            return parsed.isoformat(sep=" ") if with_time else parsed.date().isoformat()
        except ValueError:
            continue
    # parser 把 Excel 日期轉成 ISO 了，這裡補一手 fromisoformat
    try:
        parsed = datetime.fromisoformat(candidate)
        return parsed.isoformat(sep=" ") if with_time else parsed.date().isoformat()
    except ValueError:
        pass
    expected = fmt or " / ".join(ISO_DATE_FORMATS)
    raise MappingError(column, f"日期格式不符（預期 {expected}）：{text!r}")


def apply_transform(value: str | None, transform: str, column: str) -> Any:
    """把一格文字轉成正規化後的值。空值由呼叫端判斷 required，這裡回 None。"""
    if value is None or not str(value).strip():
        return None

    text = str(value).strip()
    kind, _, arg = transform.partition(":")

    if kind == "text":
        return text
    if kind == "account_no":
        # 帳號是識別字串不是數字，前導零必須留著
        return text.replace(" ", "")
    if kind == "money":
        try:
            return to_micros_rounded(text)
        except MoneyError as exc:
            raise MappingError(column, str(exc)) from exc
    if kind == "decimal":
        try:
            return str(Decimal(text.replace(",", "")))
        except InvalidOperation as exc:
            raise MappingError(column, f"數值無法解析：{text!r}") from exc
    if kind == "int":
        try:
            return int(Decimal(text.replace(",", "")))
        except (InvalidOperation, ValueError) as exc:
            raise MappingError(column, f"整數無法解析：{text!r}") from exc
    if kind == "date":
        return _as_date(text, arg or None, column, with_time=False)
    if kind == "datetime":
        return _as_date(text, arg or None, column, with_time=True)
    if kind == "email":
        lowered = text.lower()
        if not EMAIL_RE.match(lowered):
            raise MappingError(column, f"email 格式不正確：{text!r}")
        return lowered
    if kind == "bool":
        lowered = text.lower()
        if lowered in ("true", "1", "y", "yes", "是"):
            return True
        if lowered in ("false", "0", "n", "no", "否"):
            return False
        raise MappingError(column, f"布林值無法判讀：{text!r}")

    raise MappingError(column, f"未知的轉換方式：{transform!r}")


def map_row(row_number: int, values: dict[str, str | None], rules: list[MappingRule]) -> MappedRow:
    """轉換一列。

    一格失敗不會中斷整列 —— 全部錯誤一次收集起來，使用者才能一輪改完，
    不用匯入五次才看到五個錯。
    """
    result = MappedRow(row_number=row_number)
    for rule in rules:
        raw_value = values.get(rule.source_column)
        try:
            converted = apply_transform(raw_value, rule.transform, rule.source_column)
        except MappingError as exc:
            result.errors.append(exc)
            continue
        if converted is None and rule.required:
            result.errors.append(MappingError(rule.source_column, "必填欄位是空的"))
            continue
        result.normalized[rule.target_field] = converted
    return result
