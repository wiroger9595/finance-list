"""統計頁的數字。

四張圖與上方總計全部從這裡出來，所以它們天生對得起來 —— 各算各的話，同一頁
上的「期間出金」與「出金組成」遲早會差一個版本。

**幣別：對外一律台幣 micros。** 發放那幾欄（紅利、業績3%、3%/3、進場耗損、
小計）產生器算出來就是台幣，不動；入金出金是美元，乘這一列自己的匯率換成
台幣；MT 扣帳是美元且不乘匯率（見 weekly.TWD_FIELDS），這裡也乘回台幣。

入金不讀 contract.amount_twd：實測 297 列與「美元 × 匯率」完全一致，但狀態列
（出金、平倉、周年）那 53 列是空的 —— 客戶出金的 15 列全在裡面，讀它出金會
變 0。

金額那一格不是美元時（總表的 'HK30' 是港幣）amount_usd 是 None，原文在
amount_raw：倍數不猜，那幾列算成 unpriced 由畫面講出來，與匯率換不回來的
列同一套處理。

**換不出來的列不當成 0。** 匯率是 'HKD7.83651' 那種人工標記時換不成台幣，
產生器也算不出那一期的發放。擋掉整頁只會讓人看不到任何趨勢，所以這裡把它們
算成「沒算進來的列數」一起回傳，由畫面講出來。

**入金與出金都來自總表（contract），不是週表快照。** 總表把兩者記在同一張表，
差別只在金額的正負與狀態欄：金額為負、`bonus_status` 是「出金」的那一列就是客戶
出金（規則由 Robert 定案，2026-12-31）。實測 34 筆出金列每一筆都對得上早先一列
金額與匯率都相同的進場列 —— 它記的是「那筆本金出去了」，不是一張新合約。

**發放的數字即時從總表算（2026-12-31）。** 週表快照那兩張表拔掉了，出金組成的
四個分量、MT 扣帳、客戶發放排行改成每次跑一遍產生器（weekly.generate）。所以
「這一期產過週表沒有」不再影響任何一張圖 —— 原本的 covered_through 截斷與
「尚未產生週表」的灰底斜線一起拿掉了。

發放與客戶出金仍然是兩種不同的錢：那是客戶提走本金（總表的負數列），這是我們
發出去的紅利（產生器算的）。混進同一格的話，出金組成的四個分量會跟線對不起來。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal

from sqlalchemy import func, or_, select

from app import periods, weekly, weekly_reports
from app.models import Client, Contract
from app.money import from_micros, quantize_micros

# 總表上標著這個狀態、而且金額為負的那一列是客戶出金。正數的那幾列是被標記
# 「已出金」的原始進場列，它們仍然是入金 —— 狀態欄講的是這張合約後來怎麼了
OUTFLOW_STATUS = "出金"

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
    """一段期間的進出。金額都是台幣 micros。"""

    inflow: int = 0
    outflow: int = 0          # 客戶出金（總表的負數列），來源與入金同一張表
    # 週表這一期發出去的小計。**與 outflow 是兩種不同的錢**：那是客戶提走本金，
    # 這是我們發出去的紅利。混進同一格的話，出金組成的四個分量會跟線對不起來
    payouts: int = 0
    mt_debit: int = 0
    # 紅利／業績3%／3%/3／進場耗損，與 PART_FIELDS 同序
    parts: list[int] = field(default_factory=lambda: [0, 0, 0, 0])
    contracts: int = 0        # 這一段有幾張合約進場（算得出金額的）
    # 匯率或係數不是數字、這一期的發放算不出來的列數（產生器把它們擋下來了）
    unconvertible: int = 0
    unpriced: int = 0         # 金額不是美元（如 HK30）、還沒人工指定的列數
    # 金額為負、狀態卻不是「出金」的列數（實測 6 筆都是「平倉」）。入金出金
    # 兩邊都不算，只記次數 —— 猜哪一邊都是一筆錯帳，要讓畫面問得出來
    unclassified: int = 0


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


def data_range(session) -> tuple[date | None, date | None]:
    """有資料的第一天與最後一天。日期欄位的 min/max 用它，免得人挑到空白的年份。"""
    first = session.scalar(select(func.min(Contract.trade_date)))
    last = session.scalar(select(func.max(Contract.trade_date)))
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


@dataclass(frozen=True)
class _Payout:
    """即時算出來的一列發放。

    欄位名跟產生器的 PayoutLine 一樣（PART_FIELDS 直接 getattr 拿），client_code
    是順手帶下來的 —— 客戶排行要是自己再去撈一次合約，就會跟這裡算的那一批飄開。
    """

    payout_date: date
    bonus: int | None
    bonus_3pct: int | None
    bonus_3pct_third: int | None
    entry_cost: int | None
    subtotal: int
    mt_debit: int | None
    used_fx_rate: str | None
    client_code: str | None


def _payout_rows(
    session, start: date, end: date
) -> tuple[list[_Payout], list[date]]:
    """這段期間要發的錢，即時從總表算出來。回（列, 算不出來那幾列的發放日）。

    **一期一期算，不是把整段當成一期。** 紅利日在一期裡只落得到一天
    （weekly.payout_date 回的是單一天），整段當成一期的話，跨月的合約一個月
    只會算到一次 —— 期間越長漏得越多。期間邊界與週表同一套（週六到週五，
    見 app/periods.py），所以這裡的數字跟週表頁對得起來。
    """
    rows = weekly_reports.source_rows(session)
    codes = dict(session.execute(select(Contract.id, Contract.client_code)).all())
    out: list[_Payout] = []
    blocked: list[date] = []
    period_start = periods.period_of(start)[0]
    while period_start <= end:
        period_end = period_start + timedelta(days=6)
        report = weekly.generate(
            rows, period_start=period_start, period_end=period_end
        )
        # 鋪滿的期間會超出區間兩端（第一期從週六起算），發放日落在區間外的不算
        out.extend(
            _Payout(
                payout_date=line.payout_date,
                bonus=line.bonus,
                bonus_3pct=line.bonus_3pct,
                bonus_3pct_third=line.bonus_3pct_third,
                entry_cost=line.entry_cost,
                subtotal=line.subtotal,
                mt_debit=line.mt_debit,
                used_fx_rate=line.used_fx_rate,
                client_code=codes.get(line.key),
            )
            for line in report.lines
            if start <= line.payout_date <= end
        )
        blocked.extend(
            item.payout_date
            for item in report.blocked
            if start <= item.payout_date <= end
        )
        period_start = period_end + timedelta(days=1)
    return out, blocked


def _fx(contract) -> Decimal | None:
    """這張合約算錢要用的匯率。人工指定優先，與金額、係數同一條規則。

    解不出 Decimal 是正常資料（總表列 86 的 'HKD7.83651' 是 Eda 標記「要人工
    指定」的寫法），回 None 由呼叫端算進 unconvertible。
    """
    raw = contract.override_fx_rate or contract.fx_rate
    try:
        rate = Decimal((raw or "").strip())
    except (ArithmeticError, ValueError):
        return None
    return rate if rate > 0 else None


def _mt_twd(payout: _Payout) -> int:
    """MT 扣帳換成台幣。它是美元、而且不乘匯率（見 weekly.TWD_FIELDS）。

    統計頁一律台幣：同一張圖裡放台幣長條與美元線，差的是 33 倍，看圖的人不會
    發現自己在比兩種錢。
    """
    if not payout.mt_debit or not payout.used_fx_rate:
        return 0
    return quantize_micros(
        from_micros(payout.mt_debit) * Decimal(payout.used_fx_rate)
    )


def inflow_usd(contract) -> int | None:
    """這張合約算進入金的美元金額。人工指定優先，與匯率的 override 同一條規則。

    兩欄都是 None 代表這一列還沒定價：金額那一格是 'HK30' 那種非美元寫法
    （原文在 amount_raw），倍數不猜，等人填 override_amount_usd。
    """
    if contract.override_amount_usd is not None:
        return contract.override_amount_usd
    return contract.amount_usd


def inflow_twd(contract) -> int | None:
    """這張合約算進入金的台幣金額。美元金額 × 這一列的匯率。

    金額或匯率有一個解不出來就回 None —— 兩種原因由呼叫端分開記次數，混成
    同一個數字的話，畫面沒辦法告訴操作者要去修哪一欄。
    """
    usd = inflow_usd(contract)
    rate = _fx(contract)
    if usd is None or rate is None:
        return None
    return quantize_micros(from_micros(usd) * rate)


def _contract_rows(session, start: date, end: date):
    """這段期間有金額可談的合約。**入金與出金都從這一批列來**。

    還沒定價的列也要撈出來（amount_raw 有值）—— 在 SQL 這一層濾掉的話，
    畫面會少一筆錢又說不出少了什麼。金額整格空白的列才是真的沒有金額。

    正負也不在 SQL 這一層分：要不要算成出金還得看 bonus_status，而那是
    _add_contract 的事，拆成兩個查詢只會讓兩邊的條件各自飄走。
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


def _add_contract(flow: Flow, contract) -> None:
    """把一列總表加進一段的進出。

    三種去處，每一列一定落到其中一個 —— 任何一種都不可以靜靜消失：

    1. 金額為負、狀態是「出金」：客戶出金，取絕對值記進 outflow
    2. 金額為正（含狀態已經標成「出金」的那幾列）：入金。狀態欄講的是這張
       合約後來怎麼了，不是這一列記的是哪一種錢
    3. 金額為負、狀態不是「出金」：兩邊都不算，只記次數由畫面講出來

    定不出價的列也只記次數不記金額 —— 與 _add_payout 對稱，而且「N 張合約
    進場」與入金金額永遠對得起來。匯率解不出台幣的列同理，記進 unconvertible。
    """
    if inflow_usd(contract) is None:
        flow.unpriced += 1
        return
    value = inflow_twd(contract)
    if value is None:
        flow.unconvertible += 1
        return
    if value < 0:
        if contract.bonus_status == OUTFLOW_STATUS:
            flow.outflow += -value
        else:
            flow.unclassified += 1
        return
    flow.inflow += value
    flow.contracts += 1


def _add_payout(flow: Flow, payout: _Payout) -> None:
    """把一列發放加進一段的合計。

    這幾欄產生器算出來就是台幣，不必換匯；算不出來的列根本不會進到這裡
    （產生器把它們放在 report.blocked，由 _payout_rows 數成 unconvertible）。
    """
    flow.payouts += payout.subtotal
    flow.mt_debit += _mt_twd(payout)
    for i, name in enumerate(PART_FIELDS):
        flow.parts[i] += getattr(payout, name) or 0


def summary(session, start: date, end: date) -> Flow:
    """一段期間的總計。上方四格與各圖的合計都問它。"""
    total = Flow()
    for contract in _contract_rows(session, start, end):
        _add_contract(total, contract)
    payouts, blocked = _payout_rows(session, start, end)
    for payout in payouts:
        _add_payout(total, payout)
    total.unconvertible += len(blocked)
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

    for contract in _contract_rows(session, start, end):
        _add_contract(slot_for(contract.trade_date), contract)
    payouts, blocked = _payout_rows(session, start, end)
    for payout in payouts:
        _add_payout(slot_for(payout.payout_date), payout)
    for day in blocked:
        slot_for(day).unconvertible += 1
    return [(b, flows[b.start]) for b in slots]


def payout_ranking(
    session, start: date, end: date, part: str, top: int = 10
) -> list[ClientPart]:
    """每位客戶拿到多少紅利（或業績3%）。part 是 PART_FIELDS 裡的欄位名。

    用那一欄的**毛額**（台幣），不是扣掉 3%/3、進場耗損之後的小計 —— 問
    「這個客戶紅利多少」時要對得上週表上那一欄，而不是另一個減出來的數字。
    扣項與小計在出金組成與客戶排行那兩張看得到。

    併列的規矩跟 ranking() 一樣：前 top 位個別列，其餘併一列，未關聯永遠自己
    一列（那是等人處理的錢，藏進彙總列就沒有人會去處理）。
    """
    if part not in PART_FIELDS:
        part = PART_FIELDS[0]
    names = dict(session.execute(select(Client.code, Client.name)).all())
    by_code: dict[str | None, ClientPart] = {}

    payouts, _ = _payout_rows(session, start, end)
    for payout in payouts:
        value = getattr(payout, part) or 0
        code = payout.client_code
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
    """餘額走勢，以及期初。

    沒有「截斷到週表產到哪一天」這回事了（2026-12-31 拔掉快照）：入金出金本來
    就來自總表，發放也改成即時算，每一根長條都算得出來。
    """
    opening = opening_balance(session, start)
    running = opening
    out: list[tuple[Bucket, int]] = []
    for bucket, flow in rows:
        running += flow.inflow - flow.outflow
        out.append((bucket, running))
    return out, opening


def cumulative(
    session, start: date, end: date, grain: str
) -> list[tuple[Bucket, int, int]]:
    """累積入金與累積出金。兩條線的落差就是剩餘金額（見 charts.growth）。

    區間之前的進出要先墊進起點，不然換一次區間曲線就從 0 重新長 —— 那畫的
    不是累積，是當期淨額（與 opening_balance 同一個理由）。

    也沒有截斷（2026-12-31）：原本是為了「出金未知的那段不要繼續畫」，而出金
    改讀總表之後那一段算得出來，快照拔掉之後更沒有未知的日子了。
    """
    first, _ = data_range(session)
    cum_in = cum_out = 0
    if first is not None and first < start:
        prior = summary(session, first, start - timedelta(days=1))
        cum_in, cum_out = prior.inflow, prior.outflow

    out: list[tuple[Bucket, int, int]] = []
    for bucket, flow in series(session, start, end, grain):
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

    for contract in _contract_rows(session, start, end):
        value = inflow_twd(contract)
        if value is None:
            continue
        if value < 0:
            if contract.bonus_status == OUTFLOW_STATUS:
                slot(contract.client_code).outflow += -value
            continue
        slot(contract.client_code).inflow += value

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
