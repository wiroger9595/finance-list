"""合約身分，以及「這一列是新的、收過了、還是跟現有資料對不上」。

純函式：輸入 normalized 的 dict 與現有資料的 dict，不碰 DB，也不碰 FastAPI。
與 app/periods.py 同一個定位，pytest 直接餵資料。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Iterable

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
    # 金額那一格的原文，只有解不出美元時才有值（總表的 'HK30' 是港幣）。
    # 跟 amount_usd 同一格來的，所以兩欄一起比對：Eda 把那格改成數字之後，
    # 原文要跟著清掉，不然畫面會一直說這列沒定價。
    "amount_raw",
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
# Eda 在檔案裡用公式算好的值（總表 J～O）。系統自己也會算同樣的東西，收這幾欄
# 是為了逐列對帳 —— 所以人工建檔**不開放填**：人填進去的對帳值不是來自任何
# 檔案，拿它去對帳等於自己跟自己對，差異永遠是零。缺的那幾欄等 Eda 的總表
# 帶進來。
RECONCILIATION_FIELDS = (
    "bonus",
    "bonus_3pct",
    "bonus_3pct_third",
    "entry_cost",
    "subtotal",
    "amount_twd",
)

# 人工建檔的表單開放哪幾欄。身分欄（buy_account / trade_date）不在裡面 ——
# 新增時另外收，編輯時不給改：改了就是另一張合約。
#
# 從既有清單推導而不是另外手寫一份：日後 Eda 的檔案多一欄，表單自動跟上。
# 只會從檔案來的欄位，表單上不開放：原文是「那一格長怎樣」的紀錄，人在表單
# 填的是金額本身，填原文沒有意義也沒有來源。
IMPORT_ONLY_FIELDS = ("amount_raw",)

MANUAL_ENTRY_FIELDS = tuple(
    f for f in CONTRACT_COMPARE_FIELDS
    if f not in RECONCILIATION_FIELDS and f not in IMPORT_ONLY_FIELDS
)


class RowStatus(Enum):
    NEW = "new"
    SEEN = "seen"
    CONFLICT = "conflict"
    UNIDENTIFIABLE = "unidentifiable"


@dataclass
class RowDecision:
    row_number: int
    # 合約身分 (帳號, 進場日)。無法識別的列是 None
    key: tuple[str, str] | None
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


def account_name_conflicts(
    rows: Iterable[tuple[int, dict[str, Any]]],
) -> dict[int, str]:
    """一組帳號配到兩個以上姓名的列 → {列號: 理由}。

    帳號是跟著姓名開的（使用者，2026-12-30）：姓名後面那個英文尾碼就是為了
    不重複，電腦上的帳號照這個名字設。所以一組帳號配兩個姓名一定是檔案打錯。

    不擋的話那張合約的客戶是誰取決於哪一列先寫進去，而兩列都會「成功」——
    事後沒有任何畫面看得出這件事發生過。

    反過來不管：**一個姓名兩組帳號是合法的**，舊帳號平倉換新帳號就長這樣
    （總表的客戶WY3，2025-12-10 從 50056 換成 50349）。

    只看買入帳號：賣出帳號在手上那份檔一律是買入 +1，而買入帳號本身就是合約
    身分的一半，缺值的列輪不到這裡判（classify_rows 會判成無法識別）。
    """
    by_account: dict[str, dict[str, list[int]]] = {}
    for row_number, values in rows:
        account, name = values.get("buy_account"), values.get("client_name")
        if not account or not name:
            continue
        by_account.setdefault(account, {}).setdefault(name, []).append(row_number)

    conflicts: dict[int, str] = {}
    for account, names in by_account.items():
        if len(names) < 2:
            continue
        listed = "、".join(sorted(names))
        reason = (
            f"帳號 {account} 在這個檔裡配到 {len(names)} 個姓名（{listed}）。"
            "一組帳號只會屬於一位客戶，請確認這幾列的姓名。"
        )
        for row_numbers in names.values():
            for row_number in row_numbers:
                conflicts[row_number] = reason
    return conflicts


def odd_account_pairs(rows: Iterable[tuple[int, dict[str, Any]]]) -> list[int]:
    """賣出帳號不是買入帳號 +1 的列號。

    手上那份總表 371 列全部連號，但那是觀察不是規格 —— 報一聲讓人看一眼就好，
    擋下來的話哪天真的有不連號的合約就進不來了。

    帳號不是數字時不算（帳號是識別字串，前導零與字母都可能有），判斷不了的
    事不要報成問題。
    """
    odd: list[int] = []
    for row_number, values in rows:
        buy, sell = values.get("buy_account"), values.get("sell_account")
        if not buy or not sell:
            continue
        try:
            consecutive = int(sell) == int(buy) + 1
        except ValueError:
            continue
        if not consecutive:
            odd.append(row_number)
    return odd


def classify_rows(
    rows: Iterable[tuple[int, dict[str, Any]]],
    *,
    existing: dict[tuple[str, ...], dict[str, Any]],
    compare_fields: tuple[str, ...],
) -> list[RowDecision]:
    """把每一列分成 新增／已收過／衝突／無法識別。

    批次內先出現的那一列會成為後續同鍵列的比對基準：總表是累積清單，同一個
    檔案裡自己就可能有重複列，只跟 DB 比會讓兩列都寫進去而撞上唯一約束。
    """
    seen_in_batch: dict[tuple[str, ...], dict[str, Any]] = {}
    decisions: list[RowDecision] = []

    for row_number, values in rows:
        key = contract_key(values)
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
