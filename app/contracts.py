"""合約身分，以及「這一列是新的、收過了、還是跟現有資料對不上」。

純函式：輸入 normalized 的 dict 與現有資料的 dict，不碰 DB，也不碰 FastAPI。
與 app/periods.py 同一個定位，pytest 直接餵資料。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from typing import Any, Callable, Iterable

# 比對哪些欄位算「內容相同」。合約身分（buy_account / trade_date）不在其中 ——
# 它們相同是前提，不是比對項目。
#
# 這份清單同時決定三件事：比對差異、新增時塞哪些欄、覆蓋時寫哪些欄
# （見 writing.py 的 _apply_contract_fields）。所以成員必須剛好是「從 Eda 的
# 檔案讀進來的欄位」——
#
# **override_* 三欄絕對不能加進來。** 它們是人在網頁上填的，不在檔案裡；
# 加進來的話下一次重匯會把它們一起寫回 None，總表列 86 人工指定的匯率 33.1
# 就這樣靜悄悄消失，而報表數字變了不會有任何人發現。
CONTRACT_COMPARE_FIELDS = (
    "sell_account",
    "client_name",
    "amount_usd",
    "fx_rate",
    # 紅利日拆成兩欄：號數拿來分組（週報表就是按號數分），狀態留原文
    "bonus_day_of_month",
    "bonus_status",
    "rate_coefficient",
    "bonus_days",
    "receipt_note",
    # Eda 在檔案裡算好的值。收進來不是為了拿去用，是為了日後跟系統自己算的對帳
    "bonus",
    "bonus_3pct",
    "bonus_3pct_third",
    "entry_cost",
    "subtotal",
    "amount_twd",
    "doc_no",
    "remark",
)

# 手數／複利（總表 P～W）寫在 contract_lots，與 CONTRACT_COMPARE_FIELDS 同一個
# 精神：比對哪幾欄就寫哪幾欄。分成兩張表是因為規格自己劃了線 ——「截止日只影響
# 手數，不影響週報表的紅利和業績 3%」，報表那一側完全不需要認識這些欄位。
LOTS_FIELDS = (
    "system_date",
    "lots",
    "lot_days",
    "lots_subtotal",
    "compound_date",
    "compound_monthly",
    "compound_days",
    "compound_lots_subtotal",
)
PERIOD_COMPARE_FIELDS = ("bonus", "bonus_7day", "bonus_3pct", "entry_cost", "subtotal", "mt_debit")

# 週表的列也會建立合約（見 writing.write_records 的 docstring），但它只填得起
# 自己獨有的那幾欄。
#
# bonus / bonus_3pct / entry_cost / subtotal 兩張表都有，而且**同名不同義**：
# contract 上那幾欄是總表算好的對帳值，bonus_period 上那幾欄是這一期實際發的錢。
# 照整份 CONTRACT_COMPARE_FIELDS 塞的話，由週表建立的合約那四欄會變成「這一週
# 發了多少」—— 而合約列表的小計欄與總表匯出直接顯示它們，看不出哪裡不對。
#
# 從兩份清單推導而不是另外手寫一份：日後任一邊新增同名欄位，這裡自動跟上。
CONTRACT_FIELDS_FROM_PERIOD_ROW = tuple(
    f for f in CONTRACT_COMPARE_FIELDS if f not in PERIOD_COMPARE_FIELDS
)


class RowStatus(Enum):
    NEW = "new"
    SEEN = "seen"
    CONFLICT = "conflict"
    UNIDENTIFIABLE = "unidentifiable"


@dataclass
class RowDecision:
    row_number: int
    # 合約是 (帳號, 進場日)；期間發放多一段期間起日
    key: tuple[str, ...] | None
    status: RowStatus
    differences: dict[str, tuple[Any, Any]] = field(default_factory=dict)


# 合約身分欄位。這兩欄沒對到來源的話，整批每一列都會是 UNIDENTIFIABLE ——
# 匯入進得去但一列都寫不進正式資料，所以對照階段就要硬擋。
IDENTITY_FIELDS = ("buy_account", "trade_date")


def contract_key(normalized: dict[str, Any]) -> tuple[str, str] | None:
    """合約身分：買入帳號 + 進場日期。缺任一個就無法識別。

    帳號不做任何正規化 —— 前導零是帳號的一部分（見 mapper 的 account_no）。
    """
    account = normalized.get("buy_account")
    trade_date = normalized.get("trade_date")
    if not account or not trade_date:
        return None
    return str(account), str(trade_date)


def period_key_of(period_start: date) -> Callable[[dict[str, Any]], tuple[str, ...] | None]:
    """週表的身分是「合約 + 期間」。

    同一張合約每個月都會在週表再出現一次，拿合約當身分的話，第二期的發放會
    被當成第一期那筆的重複或衝突。
    """

    def key(normalized: dict[str, Any]) -> tuple[str, ...] | None:
        base = contract_key(normalized)
        return None if base is None else (*base, period_start.isoformat())

    return key


def classify_rows(
    rows: Iterable[tuple[int, dict[str, Any]]],
    *,
    existing: dict[tuple[str, ...], dict[str, Any]],
    compare_fields: tuple[str, ...],
    key_of: Callable[[dict[str, Any]], tuple[str, ...] | None] = contract_key,
) -> list[RowDecision]:
    """把每一列分成 新增／已收過／衝突／無法識別。

    批次內先出現的那一列會成為後續同鍵列的比對基準：總表是累積清單，同一個
    檔案裡自己就可能有重複列，只跟 DB 比會讓兩列都寫進去而撞上唯一約束。
    """
    seen_in_batch: dict[tuple[str, ...], dict[str, Any]] = {}
    decisions: list[RowDecision] = []

    for row_number, values in rows:
        key = key_of(values)
        if key is None:
            decisions.append(RowDecision(row_number, None, RowStatus.UNIDENTIFIABLE))
            continue

        baseline = seen_in_batch.get(key) or existing.get(key)
        if baseline is None:
            seen_in_batch[key] = values
            decisions.append(RowDecision(row_number, key, RowStatus.NEW))
            continue

        differences = {
            f: (baseline.get(f), values.get(f))
            for f in compare_fields
            if baseline.get(f) != values.get(f)
        }
        status = RowStatus.CONFLICT if differences else RowStatus.SEEN
        decisions.append(RowDecision(row_number, key, status, differences))

    return decisions
