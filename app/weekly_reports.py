"""週報表要用的資料。

與 app/weekly.py 的分工跟 exports.py / exporting.py 同一套：那邊是純函式
（算錢），這邊碰 DB（撈合約、算碰撞警示）。

**不落地。** 2026-12-31 拔掉 weekly_report / weekly_payout 兩張快照表，發放
一律每次從總表算（使用者決定）—— 那兩張表記的東西總表上都有，而重算一份
快照又會換掉一批 id，已匯出的那些錢就對不回去了。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import weekly
from app.contracts import IDENTITY_FIELDS, contract_key
from app.models import Contract, ImportBatch, RawRecord

# 產生器吃得到的欄位。只撈這幾欄而不是整個 Contract：產生器不認識資料庫，
# 多撈的欄位只會讓「它到底用了什麼算」變模糊
SOURCE_FIELDS = (
    "id", "trade_date", "amount_usd", "amount_raw", "override_amount_usd",
    "bonus_day_of_month", "bonus_status",
    "fx_rate", "override_fx_rate", "rate_coefficient", "override_rate_coefficient",
    "bonus_days",
)

@dataclass(frozen=True)
class Collisions:
    """總表身分撞號的狀況（docs/eda-問題清單.md A0）。

    撞號的那幾列是不同的錢（同一帳號同一天簽的不同金額合約），進資料庫時被
    合併成一列 —— 所以這一期會少發。

    **merged_rows 是整份總表的全域數字，affected_rows 才是這一期的。** 兩個
    分開是因為撞號大多發生在很久以前的合約上，跟當下這一期毫無關係 —— 拿全域
    數字去說「這一期不完整」，等於每一期都喊狼來了，真正少發的那幾期反而被
    淹掉。紅字看 affected_rows，A0 的追蹤看 merged_rows。
    """

    merged_rows: int        # 整份總表撞掉幾列
    groups: list[str]
    shortfall_twd: int | None
    affected_rows: int = 0  # 其中有幾列本來該在這一期發


def source_rows(session: Session) -> list[dict]:
    """資料庫裡的合約，轉成產生器吃得下的 dict。"""
    columns = [getattr(Contract, name) for name in SOURCE_FIELDS]
    return [
        dict(zip(SOURCE_FIELDS, row))
        for row in session.execute(select(*columns)).all()
    ]


def _raw_rows(session: Session) -> list[dict] | None:
    """最近一次成功匯入的總表批次的**全部**原始列，撞號的也在裡面。

    拿它跟資料庫算出來的結果相減，就知道撞號害這一期少發多少。沒有已完成的
    總表批次就回 None —— 那時候不是「沒有碰撞」，是「算不出來」，兩者不能混為一談。
    """
    # 不再依 record_kind 過濾：週表匯入拔掉之後，committed 的批次就只有總表
    # 一種。留著那個條件反而是陷阱 —— 它是個沒人再維護的欄位，哪天值不對
    # 就會靜靜回 None，而 None 的意思是「算不出來」。
    batch_id = session.scalar(
        select(ImportBatch.id)
        .where(ImportBatch.status == "committed")
        .order_by(ImportBatch.id.desc())
        .limit(1)
    )
    if batch_id is None:
        return None

    rows = []
    for record_id, normalized in session.execute(
        select(RawRecord.id, RawRecord.normalized).where(RawRecord.batch_id == batch_id)
    ).all():
        # IDENTITY_FIELDS 一起帶：collisions 要拿「買入帳號＋進場日」當身分，
        # 而 SOURCE_FIELDS 是「產生器算錢要用的欄位」，裡面沒有 buy_account。
        # 漏掉的話每一列的帳號都是 None，同一天的列會全部被算成撞號 ——
        # 372 列報出 155 筆，真正的只有 2 筆。
        row = {name: normalized.get(name) for name in (*SOURCE_FIELDS, *IDENTITY_FIELDS)}
        # normalized 的日期是 transform 轉出來的 ISO 字串，產生器要的是 date
        if isinstance(row.get("trade_date"), str):
            row["trade_date"] = date.fromisoformat(row["trade_date"])
        # 原始列沒有 contract.id，用 raw_record 的 id 當識別
        row["id"] = record_id
        rows.append(row)
    return rows


def collisions(session: Session, *, period_start: date, period_end: date) -> Collisions:
    """這一期因為身分撞號少發了多少。

    撞號的列根本沒進 contract（匯入時被判成衝突），所以查 contract 是查不到的
    —— 要回頭看 raw_record 留著的原始列。
    """
    raw = _raw_rows(session)
    if raw is None:
        return Collisions(0, [], None)

    # 身分缺一半的列一開始就濾掉，底下三個數字（撞掉幾列、少發幾列、少發多少
    # 錢）才是在講同一組列。帳號空白的列（小計列之類）進不了 contract，但那是
    # 「沒有身分」不是「撞號」—— 留著的話它們會互相「撞」成一大群，而且它們的
    # 錢會被算進 shortfall，畫面就會說「1 列撞號，少發 9,600」。
    identified = [row for row in raw if contract_key(row) is not None]

    seen: dict[tuple, int] = {}
    for row in identified:
        key = contract_key(row)
        seen[key] = seen.get(key, 0) + 1
    merged = sum(count - 1 for count in seen.values() if count > 1)
    groups = [
        f"{account}　{entry}（{count} 列）"
        for (account, entry), count in sorted(seen.items(), key=lambda item: -item[1])
        if count > 1
    ]
    if not merged:
        return Collisions(0, [], 0)

    # 「照原始檔有身分的列算」與「照資料庫算」的差：差幾列、差多少錢，都是
    # 這一期真正被撞號吃掉的量。兩邊的列數會差，差的就是被合併掉的那幾列
    whole = weekly.generate(identified, period_start=period_start, period_end=period_end)
    partial = weekly.generate(
        source_rows(session), period_start=period_start, period_end=period_end
    )
    shortfall = _subtotal(whole.lines) - _subtotal(partial.lines)
    affected = len(whole.lines) - len(partial.lines)
    return Collisions(merged, groups[:5], shortfall, affected)


def _subtotal(lines) -> int:
    return sum(line.subtotal for line in lines)
