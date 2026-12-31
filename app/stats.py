"""統計頁的數字。

四張圖與上方總計全部從這裡出來，所以它們天生對得起來 —— 各算各的話，同一頁
上的「期間出金」與「出金組成」遲早會差一個版本。

**幣別：對外一律美元 micros。** 入金（contract.amount_usd，人工指定時是
override_amount_usd）與 MT 扣帳本來就是美元；快照上那五個金額欄是台幣，用那
一列自己的 used_fx_rate 換回來，走 crm.to_usd_micros —— 與 CRM 匯出同一份
實作，不另外寫一套。

金額那一格不是美元時（總表的 'HK30' 是港幣）amount_usd 是 None，原文在
amount_raw：倍數不猜，那幾列算成 unpriced 由畫面講出來，與匯率換不回來的
列同一套處理。

**換不回來的列不當成 0。** 匯率是 'HKD7.83651' 那種人工標記時，crm 會丟
CannotConvert；匯出必須整批擋下來，但統計頁擋掉整頁只會讓人看不到任何趨勢。
所以這裡把它們算成「沒算進來的列數」一起回傳，由畫面講出來。

**只看已產生的快照。** 週表還沒產到的日子，出金是未知不是 0（covered_through），
畫面要把那一段標成未涵蓋，不是畫一條掉到底的線。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta

from sqlalchemy import func, or_, select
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
    contracts: int = 0        # 這一段有幾張合約進場（算得出金額的）
    unconvertible: int = 0    # 匯率解不出來、沒算進出金的列數
    unpriced: int = 0         # 金額不是美元（如 HK30）、還沒人工指定的列數


@dataclass
class ClientFlow:
    """客戶排行的一列。沒有客戶編號的是彙總列或未關聯。"""

    name: str
    code: str
    inflow: int = 0
    outflow: int = 0


@dataclass
class ClientPart:
    """客戶發放排行的一列。amount 是下拉選到的那一欄（紅利或業績3%）。"""

    name: str
    code: str
    amount: int = 0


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


def inflow_usd(contract) -> int | None:
    """這張合約算進入金的美元金額。人工指定優先，與匯率的 override 同一條規則。

    兩欄都是 None 代表這一列還沒定價：金額那一格是 'HK30' 那種非美元寫法
    （原文在 amount_raw），倍數不猜，等人填 override_amount_usd。
    """
    if contract.override_amount_usd is not None:
        return contract.override_amount_usd
    return contract.amount_usd


def _inflow_rows(session, start: date, end: date):
    """這段期間有金額可談的合約。

    還沒定價的列也要撈出來（amount_raw 有值）—— 在 SQL 這一層濾掉的話，
    畫面會少一筆錢又說不出少了什麼。金額整格空白的列才是真的沒有金額。
    """
    stmt = select(Contract).where(
        Contract.trade_date >= start,
        Contract.trade_date <= end,
        or_(
            Contract.amount_usd.is_not(None),
            Contract.override_amount_usd.is_not(None),
            Contract.amount_raw.is_not(None),
        ),
    )
    return session.scalars(stmt).all()


def _add_inflow(flow: Flow, contract) -> None:
    """把一張合約加進一段的入金。定不出價的列只記次數，不記金額 ——
    與 _add_payout 對稱，而且「N 張合約進場」與入金金額永遠對得起來。"""
    value = inflow_usd(contract)
    if value is None:
        flow.unpriced += 1
        return
    flow.inflow += value
    flow.contracts += 1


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
        _add_inflow(total, contract)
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
        _add_inflow(slot_for(contract.trade_date), contract)
    for payout in _payout_rows(session, start, end):
        _add_payout(slot_for(payout.payout_date), payout)
    return [(b, flows[b.start]) for b in slots]


def payout_ranking(
    session, start: date, end: date, part: str, top: int = 10
) -> list[ClientPart]:
    """每位客戶拿到多少紅利（或業績3%）。part 是 PART_FIELDS 裡的欄位名。

    用快照上那一欄的**毛額**，不是扣掉 3%/3、進場耗損之後的小計 —— 問
    「這個客戶紅利多少」時要對得上週表上那一欄，而不是另一個減出來的數字。
    扣項與小計在出金組成與客戶排行那兩張看得到。

    併列的規矩跟 ranking() 一樣：前 top 位個別列，其餘併一列，未關聯永遠自己
    一列（那是等人處理的錢，藏進彙總列就沒有人會去處理）。
    """
    if part not in PART_FIELDS:
        part = PART_FIELDS[0]
    names = dict(session.execute(select(Client.code, Client.name)).all())
    by_code: dict[str | None, ClientPart] = {}

    for payout in _payout_rows(session, start, end):
        value = _usd(payout, part)
        if value is None:
            continue
        code = payout.contract.client_code if payout.contract else None
        if code not in by_code:
            by_code[code] = ClientPart(
                name=names.get(code, "未知客戶") if code else "未關聯", code=code or ""
            )
        by_code[code].amount += value

    unlinked = by_code.pop(None, None)
    named = sorted(by_code.values(), key=lambda r: r.amount, reverse=True)
    rows = named[:top]
    rest = named[top:]
    if rest:
        rows.append(ClientPart(name=f"其他 {len(rest)} 位", code="",
                               amount=sum(r.amount for r in rest)))
    if unlinked:
        rows.append(unlinked)
    return rows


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


def cumulative(
    session, start: date, end: date, grain: str
) -> list[tuple[Bucket, int, int]]:
    """累積入金與累積出金。兩條線的落差就是剩餘金額（見 charts.growth）。

    區間之前的進出要先墊進起點，不然換一次區間曲線就從 0 重新長 —— 那畫的
    不是累積，是當期淨額（與 opening_balance 同一個理由）。

    一樣只走到週表涵蓋得到的那一桶：出金未知的那段繼續畫，兩線的落差會一路
    擴大，看起來像賺得更多。
    """
    covered = covered_through(session)
    first, _ = data_range(session)
    cum_in = cum_out = 0
    if first is not None and first < start:
        prior = summary(session, first, start - timedelta(days=1))
        cum_in, cum_out = prior.inflow, prior.outflow

    out: list[tuple[Bucket, int, int]] = []
    for bucket, flow in series(session, start, end, grain):
        if covered is None or bucket.end > covered:
            break
        cum_in += flow.inflow
        cum_out += flow.outflow
        out.append((bucket, cum_in, cum_out))
    return out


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
        value = inflow_usd(contract)
        if value is not None:
            slot(contract.client_code).inflow += value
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
