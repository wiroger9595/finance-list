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

TRANSFORMS = (
    "text", "money", "money_text", "decimal", "decimal_text", "int", "date",
    "datetime", "email", "account_no", "bool", "bonus_day",
)

# 會一次產出多個內部欄位的 transform，以及它產出哪幾個。
#
# 一般的 transform 是「一個來源欄 → 一個內部欄位」，target_field 就是
# normalized 的 key。紅利日不是：來源檔的 F 欄一格裡同時裝著日期和狀態
# （「每月 02 號」或「出金」），而這兩件事在 contract 上是兩欄。
#
# 拆的位置刻意放在這裡而不是寫入層：CONTRACT_COMPARE_FIELDS 一份清單同時
# 決定比對、新增、覆蓋三件事，前提是 normalized 的 key 就是 contract 的欄名。
# 在寫入層拆會讓那個前提不成立。
#
# 代價是這類 transform 的 target_field 不等於 normalized 的 key —— 所以列在
# 這裡，是明寫的例外而不是隱性行為。
SPLIT_TRANSFORMS = {
    "bonus_day": ("bonus_day_of_month", "bonus_status"),
    "money_text": ("amount_usd", "amount_raw"),
}

# 拆出來的欄位在畫面上叫什麼。預覽頁的表頭用的是對照設定的 display_name
# （「紅利日」），一格拆成兩欄之後兩個表頭會長得一模一樣 —— 審核者分不出
# 哪一欄是號數、哪一欄是狀態。
SPLIT_FIELD_LABELS = {
    "bonus_day_of_month": "號數", "bonus_status": "狀態",
    "amount_usd": "金額(US$)", "amount_raw": "原文",
}

# 「每月 02 號」：來源檔補零又帶空格，但不能假設它永遠這樣寫
_BONUS_DAY_RE = re.compile(r"^每月\s*(\d{1,2})\s*號$")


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
    if kind == "money_text":
        # 一格兩件事：解得出是美元金額，解不出是原文（總表的 'HK30' 是港幣）。
        # 與 decimal_text 同一個精神，差別在金額會被加總 —— 原文不能塞進
        # amount_usd，不然 SUM 會把它當成 0 還是當成錢全看後端心情。
        #
        # 倍數不猜：HK30 是 30 還是 300 只有 Eda 知道，猜錯就是一筆不會報錯的
        # 錯帳。amount_usd 留 None，報表側本來就會擋（見 weekly 的 _why）。
        #
        # 真的打錯字的格子也會被留下來。那是刻意的：整列丟掉的代價是客戶、
        # 進場日、紅利日跟著消失，而原文留著至少看得見、改得掉。
        try:
            return {"amount_usd": to_micros_rounded(text), "amount_raw": None}
        except MoneyError:
            return {"amount_usd": None, "amount_raw": text}
    if kind == "decimal":
        try:
            return str(Decimal(text.replace(",", "")))
        except InvalidOperation as exc:
            raise MappingError(column, f"數值無法解析：{text!r}") from exc
    if kind == "decimal_text":
        # 解得出就正規化，解不出原文照存而且不報錯。
        #
        # 總表列 86 的匯率是 'HKD7.83651' —— 那是 Eda 標記「這列要人工指定匯率」
        # 的寫法，不是打錯字。濾掉整列會讓 20261212-20261218 的紅利合計少
        # 24,825；把 HKD 砍掉只留 7.83651 會算出 5,877（差 18,948，而且不報錯）。
        # 兩種都比原文照存糟。算報表那一側解不出 Decimal 就擋住不發，所以錯的
        # 匯率不會變成錢。
        try:
            return str(Decimal(text.replace(",", "")))
        except InvalidOperation:
            return text
    if kind == "bonus_day":
        # 一格兩件事：日期或狀態，不會同時有。見 SPLIT_TRANSFORMS。
        matched = _BONUS_DAY_RE.match(text)
        if matched is not None:
            return {"bonus_day_of_month": int(matched.group(1)), "bonus_status": None}
        # 狀態不比對白名單：實測只有出金／平倉／周年(已平倉) 三種，但 Eda 哪天
        # 多寫一種，整批資料不該因此進不來
        return {"bonus_day_of_month": None, "bonus_status": text}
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
        split_targets = SPLIT_TRANSFORMS.get(rule.transform.partition(":")[0])
        if split_targets is not None:
            # 空格子也要讓兩個欄位都現身（值是 None），否則比對時這張合約會缺 key，
            # 看起來像「這一欄沒對到來源」而不是「來源是空的」
            result.normalized.update(
                dict.fromkeys(split_targets) if converted is None else converted
            )
            continue
        result.normalized[rule.target_field] = converted
    return result
