"""產生、保存與比對週報表快照。

與 app/weekly.py 的分工跟 exports.py / exporting.py 同一套：那邊是純函式
（算錢），這邊碰 DB（撈合約、upsert 快照、算碰撞警示）。不自己 commit ——
呼叫端把產生與留痕放在同一個交易裡。
"""

from __future__ import annotations

from collections.abc import Iterable

from dataclasses import dataclass
from datetime import date
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import weekly
from app.contracts import IDENTITY_FIELDS, contract_key
from app.models import (
    BonusPeriod,
    Contract,
    ExportLine,
    ExportRecord,
    ImportBatch,
    RawRecord,
    SourceProfile,
    WeeklyPayout,
    WeeklyReport,
)

# 產生器吃得到的欄位。只撈這幾欄而不是整個 Contract：產生器不認識資料庫，
# 多撈的欄位只會讓「它到底用了什麼算」變模糊
SOURCE_FIELDS = (
    "id", "trade_date", "amount_usd", "bonus_day_of_month", "bonus_status",
    "fx_rate", "override_fx_rate", "rate_coefficient", "override_rate_coefficient",
    "bonus_days",
)

# 快照上每一期要比對的金額欄。與 weekly.PayoutLine 同名，upsert 直接照抄
AMOUNT_FIELDS = (
    "bonus", "bonus_3pct", "bonus_3pct_third", "entry_cost", "subtotal", "mt_debit",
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


@dataclass(frozen=True)
class Change:
    """重算後某一列的某個金額變了。"""

    payout: WeeklyPayout
    field: str
    before: int | None
    after: int | None
    exported: bool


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
    batch_id = session.scalar(
        select(ImportBatch.id)
        .join(SourceProfile, ImportBatch.profile_code == SourceProfile.code)
        .where(ImportBatch.status == "committed", SourceProfile.record_kind == "contract")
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


def changes(session: Session, report: weekly.Report, *, exported_ids: set[int]) -> list[Change]:
    """重算之後哪些列的金額會變，以及其中哪些已經匯出過。

    已匯出又變了是最危險的一種：那筆錢可能已經上傳 CRM，快照悄悄改成新數字，
    之後對帳就再也對不回去。所以寫入之前要先把這份清單給人看過。
    """
    existing = {
        payout.contract_id: payout
        for payout in session.scalars(
            select(WeeklyPayout).where(WeeklyPayout.period_start == report.period_start)
        )
    }
    out: list[Change] = []
    for line in report.lines:
        payout = existing.get(line.key)
        if payout is None:
            continue
        for field in AMOUNT_FIELDS:
            before, after = getattr(payout, field), getattr(line, field)
            if (before or 0) != (after or 0):
                out.append(Change(payout, field, before, after, payout.id in exported_ids))
    return out


def save(
    session: Session,
    report: weekly.Report,
    *,
    actor: str,
    collision: Collisions,
) -> WeeklyReport:
    """把產生結果寫成快照。既有的列是 **update 不是重建** —— 見 WeeklyPayout 的說明。"""
    record = WeeklyReport(
        period_start=report.period_start,
        period_end=report.period_end,
        rule_version=report.rule_version,
        generated_by=actor,
        line_count=len(report.lines),
        blocked_count=len(report.blocked),
        subtotal_twd=_subtotal(report.lines),
        # 存這一期少掉幾列，不是整份總表撞掉幾列 —— 這一欄是給
        # periods.html 說「這一段的金額不完整」用的，它問的是這一期
        collision_contracts=collision.affected_rows,
        collision_note="；".join(collision.groups) or None,
    )
    session.add(record)
    session.flush()

    existing = {
        payout.contract_id: payout
        for payout in session.scalars(
            select(WeeklyPayout).where(WeeklyPayout.period_start == report.period_start)
        )
    }
    produced = set()
    for line in report.lines:
        payout = existing.get(line.key)
        if payout is None:
            payout = WeeklyPayout(contract_id=line.key, period_start=report.period_start)
            session.add(payout)
        payout.period_end = report.period_end
        payout.section = line.section
        payout.payout_date = line.payout_date
        for field in AMOUNT_FIELDS:
            setattr(payout, field, getattr(line, field))
        payout.used_fx_rate = line.used_fx_rate
        payout.used_rate_coefficient = line.used_rate_coefficient
        payout.report_id = record.id
        produced.add(line.key)

    # 上一次算得出、這一次算不出來的列（例如匯率被改成非數字）要清掉，
    # 不然畫面上會留著一筆再也沒有來源的錢
    for contract_id, payout in existing.items():
        if contract_id not in produced:
            session.delete(payout)
    return record


def latest(session: Session, period_start: date) -> WeeklyReport | None:
    return session.scalars(
        select(WeeklyReport)
        .where(WeeklyReport.period_start == period_start)
        .order_by(WeeklyReport.generated_at.desc(), WeeklyReport.id.desc())
        .limit(1)
    ).first()


def periods(session: Session) -> list[tuple[date, date]]:
    """已經產生過的期間（起日, 迄日），新到舊。

    迄日一起撈而不是拿起日 +6 推：期間可以手動指定起訖，不保證剛好是七天。
    """
    return list(
        session.execute(
            select(WeeklyReport.period_start, WeeklyReport.period_end).distinct()
            .order_by(WeeklyReport.period_start.desc())
        ).all()
    )


def by_ids(session: Session, report_ids: Iterable[int | None]) -> list[WeeklyReport]:
    """畫面上那些列各自出自哪一份快照，新到舊。

    從列反查而不是照期間撈：一段期間可能橫跨好幾份快照，而篩選之後畫面上
    留下的可能只來自其中一份 —— 列出沒有任何一列在畫面上的那幾份只會讓人
    去找找不到的列。
    """
    wanted = {rid for rid in report_ids if rid is not None}
    if not wanted:
        return []
    return list(
        session.scalars(
            select(WeeklyReport)
            .where(WeeklyReport.id.in_(wanted))
            .order_by(WeeklyReport.period_start.desc())
        ).all()
    )


def imported_totals(session: Session, period_start: date) -> dict[int, BonusPeriod]:
    """同一期匯入進來的那份（Eda 的答案），依合約編號擺好給畫面對帳用。"""
    return {
        row.contract_id: row
        for row in session.scalars(
            select(BonusPeriod).where(BonusPeriod.period_start == period_start)
        )
    }


def exported_payout_ids(session: Session, period_start: date) -> set[int]:
    """這一期已經出現在某一份還沒作廢的匯出裡的快照列。

    不分金額欄：重算保護問的是「這筆錢已經被帶出去過了嗎」，任何一欄出過都算。
    """
    return set(
        session.scalars(
            select(ExportLine.source_id)
            .join(ExportRecord, ExportRecord.code == ExportLine.export_code)
            .join(WeeklyPayout, WeeklyPayout.id == ExportLine.source_id)
            .where(
                ExportLine.source_kind == "weekly",
                ExportRecord.status != "voided",
                WeeklyPayout.period_start == period_start,
            )
        ).all()
    )
