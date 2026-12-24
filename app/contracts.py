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
CONTRACT_COMPARE_FIELDS = ("sell_account", "client_name", "amount_usd", "bonus_day", "fx_rate")
PERIOD_COMPARE_FIELDS = ("bonus", "bonus_7day", "bonus_3pct", "entry_cost", "subtotal", "mt_debit")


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
