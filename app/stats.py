"""統計頁的數字。

四張圖與上方總計全部從這裡出來，所以它們天生對得起來 —— 各算各的話，同一頁
上的「期間出金」與「出金組成」遲早會差一個版本。

**幣別：對外一律美元 micros。** 入金（contract.amount_usd）與 MT 扣帳本來就是
美元；快照上那五個金額欄是台幣，用那一列自己的 used_fx_rate 換回來，走
crm.to_usd_micros —— 與 CRM 匯出同一份實作，不另外寫一套。

**換不回來的列不當成 0。** 匯率是 'HKD7.83651' 那種人工標記時，crm 會丟
CannotConvert；匯出必須整批擋下來，但統計頁擋掉整頁只會讓人看不到任何趨勢。
所以這裡把它們算成「沒算進來的列數」一起回傳，由畫面講出來。

**只看已產生的快照。** 週表還沒產到的日子，出金是未知不是 0（covered_through），
畫面要把那一段標成未涵蓋，不是畫一條掉到底的線。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import joinedload

from app import crm
from app.models import Client, Contract, WeeklyPayout, WeeklyReport

# 出金組成的四個分量，印出來的順序就是這個順序（上方發放項、下方扣項）
PART_FIELDS = ("bonus", "bonus_3pct", "bonus_3pct_third", "entry_cost")
PART_LABELS = ("紅利", "業績3%", "3%/3", "進場耗損")

DAY, WEEK, MONTH = "day", "week", "month"


@dataclass(frozen=True)
class Bucket:
    """一根長條涵蓋的那一段。"""

    start: date
    end: date
    label: str


@dataclass
class Flow:
    """一段期間的進出。金額都是美元 micros。"""

    inflow: int = 0
    outflow: int = 0
    mt_debit: int = 0
    # 紅利／業績3%／3%/3／進場耗損，與 PART_FIELDS 同序
    parts: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    contracts: int = 0        # 這一段有幾張合約進場
    unconvertible: int = 0    # 匯率解不出來、沒算進出金的列數


@dataclass
class ClientFlow:
    """客戶排行的一列。沒有客戶編號的是彙總列或未關聯。"""

    name: str
    code: str
    inflow: int = 0
    outflow: int = 0


def covered_through(session) -> date | None:
    """週表產到哪一天。回 None 代表一份快照都還沒有。"""
    return session.scalar(select(func.max(WeeklyReport.period_end)))


def data_range(session) -> tuple[date | None, date | None]:
    """有資料的第一天與最後一天。日期欄位的 min/max 用它，免得人挑到空白的年份。"""
    first = session.scalar(select(func.min(Contract.trade_date)))
    last = session.scalar(select(func.max(Contract.trade_date)))
    last_payout = session.scalar(select(func.max(WeeklyPayout.payout_date)))
    if last_payout and (last is None or last_payout > last):
        last = last_payout
    return first, last


def grain_for(start: date, end: date) -> str:
    """期間一長就不能再一天一根 —— 365 根長條在 1100px 裡只會糊成一片。"""
    days = (end - start).days + 1
    if days <= 70:
        return DAY
    return WEEK if days <= 400 else MONTH


def buckets(start: date, end: date, grain: str) -> list[Bucket]:
    out: list[Bucket] = []
    cursor = start
    while cursor <= end:
        if grain == DAY:
            stop = cursor
            label = f"{cursor:%m/%d}"
        elif grain == WEEK:
            stop = min(cursor + timedelta(days=6), end)
            label = f"{cursor:%m/%d}–{stop:%m/%d}"
        else:
            # 下個月 1 號往前一天 = 這個月最後一天
            nxt = date(cursor.year + cursor.month // 12, cursor.month % 12 + 1, 1)
            stop = min(nxt - timedelta(days=1), end)
            label = f"{cursor.month} 月"
        out.append(Bucket(cursor, stop, label))
        cursor = stop + timedelta(days=1)
    return out


def _payout_rows(session, start: date, end: date):
    """這段期間的發放，連同合約（要用它的客戶編號）。"""
    stmt = (
        select(WeeklyPayout)
        .options(joinedload(WeeklyPayout.contract))
        .where(WeeklyPayout.payout_date >= start, WeeklyPayout.payout_date <= end)
    )
    return session.scalars(stmt).unique().all()


def _usd(payout, name: str) -> int | None:
    """快照上的一個金額換成美元。換不回來回 None，由呼叫端算進 unconvertible。"""
    value = getattr(payout, name)
    if value is None:
        return 0
    try:
        return crm.to_usd_micros(value, field=name, fx_rate=payout.used_fx_rate)
    except crm.CannotConvert:
        return None


def _inflow_rows(session, start: date, end: date):
    stmt = select(Contract).where(
        Contract.trade_date >= start,
        Contract.trade_date <= end,
        Contract.amount_usd.is_not(None),
    )
    return session.scalars(stmt).all()


def _add_payout(flow: Flow, payout) -> None:
    """把一列發放加進一段的合計。換不回美元的列只記次數，不記金額。"""
    subtotal = _usd(payout, "subtotal")
    if subtotal is None:
        flow.unconvertible += 1
        return
    flow.outflow += subtotal
    flow.mt_debit += payout.mt_debit or 0
    for i, name in enumerate(PART_FIELDS):
        flow.parts[i] += _usd(payout, name) or 0


def summary(session, start: date, end: date) -> Flow:
    """一段期間的總計。上方四格與各圖的合計都問它。"""
    total = Flow()
    for contract in _inflow_rows(session, start, end):
        total.inflow += contract.amount_usd
        total.contracts += 1
    for payout in _payout_rows(session, start, end):
        _add_payout(total, payout)
    return total


def series(session, start: date, end: date, grain: str) -> list[tuple[Bucket, Flow]]:
    """每一根長條的進出。一次撈完再分桶 —— 一根一次查會變成 N+1。"""
    slots = buckets(start, end, grain)
    flows = {b.start: Flow() for b in slots}
    edges = [b.start for b in slots]

    def slot_for(day: date) -> Flow:
        # 桶是連續的，用「最後一個不晚於 day 的桶起點」找，不必逐桶比對
        lo, hi = 0, len(edges) - 1
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if edges[mid] <= day:
                lo = mid
            else:
                hi = mid - 1
        return flows[edges[lo]]

    for contract in _inflow_rows(session, start, end):
        flow = slot_for(contract.trade_date)
        flow.inflow += contract.amount_usd
        flow.contracts += 1
    for payout in _payout_rows(session, start, end):
        _add_payout(slot_for(payout.payout_date), payout)
    return [(b, flows[b.start]) for b in slots]


def opening_balance(session, before: date) -> int:
    """這一天之前累積下來的餘額：所有已結算的入金減出金。

    沒有「期初餘額」這種欄位，餘額就是進出相減的結果 —— 所以區間往前推一天，
    期初也要跟著重算，不能快取成一個常數。
    """
    first, _ = data_range(session)
    if first is None or before <= first:
        return 0
    total = summary(session, first, before - timedelta(days=1))
    return total.inflow - total.outflow


def balance_series(
    session, start: date, end: date, rows: list[tuple[Bucket, Flow]]
) -> tuple[list[tuple[Bucket, int]], int]:
    """餘額走勢，以及期初。只畫到週表涵蓋得到的那一桶為止。"""
    covered = covered_through(session)
    opening = opening_balance(session, start)
    running = opening
    out: list[tuple[Bucket, int]] = []
    for bucket, flow in rows:
        if covered is None or bucket.end > covered:
            break
        running += flow.inflow - flow.outflow
        out.append((bucket, running))
    return out, opening


def ranking(session, start: date, end: date, top: int = 10) -> list[ClientFlow]:
    """客戶排行。前 top 位個別列，其餘併一列，未關聯的錢永遠自己一列。

    未關聯不併進「其他」：那是等人處理的錢，藏在彙總列裡就沒有人會去處理
    （contract.client_code 可為空，見 migration f2a61c84de95）。
    """
    names = dict(session.execute(select(Client.code, Client.name)).all())
    by_code: dict[str | None, ClientFlow] = {}

    def slot(code: str | None) -> ClientFlow:
        if code not in by_code:
            by_code[code] = ClientFlow(
                name=names.get(code, "未知客戶") if code else "未關聯", code=code or ""
            )
        return by_code[code]

    for contract in _inflow_rows(session, start, end):
        slot(contract.client_code).inflow += contract.amount_usd
    for payout in _payout_rows(session, start, end):
        value = _usd(payout, "subtotal")
        if value is None:
            continue
        slot(payout.contract.client_code if payout.contract else None).outflow += value

    unlinked = by_code.pop(None, None)
    named = sorted(by_code.values(), key=lambda r: r.inflow, reverse=True)
    rows = named[:top]
    rest = named[top:]
    if rest:
        rows.append(ClientFlow(
            name=f"其他 {len(rest)} 位", code="",
            inflow=sum(r.inflow for r in rest), outflow=sum(r.outflow for r in rest),
        ))
    if unlinked:
        rows.append(unlinked)
    return rows
