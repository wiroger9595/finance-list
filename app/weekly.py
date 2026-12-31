"""週報表產生器：從總表（contract）算出某一期要發的錢。

純函式：輸入合約的 dict 與期間，輸出每一列要發多少。不碰 DB、不碰 FastAPI，
與 app/periods.py、app/contracts.py、app/exporting.py 同一個定位。

規則不是從規格 PDF 抄的，是 2026-12-29 拿 `W專案-測試.xlsx` 的 6 張週表反推
驗證出來的：370 列的列集合 100% 重現（漏 0 多 0），紅利合計 6 週有 5 週分毫
不差。驗收測試把那 6 張表釘死，規則改壞了會當場炸。

**進位看總表的公式，不看週表的數字。** 總表 J/K/L/M 四欄全欄同一條公式：
紅利 `=ROUND(H*I*G*E/$F$2,0)` 與 3%/3 `=ROUND(E*G*3%/3,0)` 包著 ROUND，
業績3% `=E*G*3%` 與進場耗損 `=E/20000*G*30` **沒有**。週表上那兩欄看起來都是
整數，是 Eda 謄過去時手打進位的 —— 8 列業績列裡 5 列的 3% 欄連 .5 都還留著，
進場耗損則是 8 列全被進成整數。照週表挑規則會挑到她的手誤。

**一張表裡有兩種幣別**：紅利、0.03、3%/3、進場耗損、小計都乘過匯率，是
**台幣**；MT 扣帳沒乘匯率，是**美元**。兩者同樣以整數 micros 存放，但絕對不能
互相加總 —— TWD_FIELDS 把這條線劃出來，呼叫端顯示與匯出時要照它分開處理。
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Iterable, Mapping

from app.money import MoneyError, from_micros, quantize_micros

# 規則版本。已經發出去的那幾期必須還能說出自己是用哪一版算的 —— 所以它跟著
# 快照一起存。改了算法就要升版號，否則同一個號碼底下會有兩套規則。
#
#   v1  五個台幣欄一律進位到元（照 Eda 週表上的整數反推的）
#   v2  2026-12-29 改照總表的公式：業績3% 與進場耗損不進位（見 _exact）。
#       週表上那兩欄的整數是謄寫時手打進位的，不是規則。
#
# MT 扣帳係數（_MT_COEFFICIENT）等 Eda 回覆 docs/eda-問題清單.md G3 之後會有 v3。
RULE_VERSION = "v2"

# 兩個區塊。實測六期都互斥（同一張合約同一期不會同時出現在兩區），所以它不是
# 身分的一部分，只是說明這一列為什麼會在這裡
BONUS = "bonus"   # 紅利區：紅利日落在本期
PERF3 = "perf3"   # 業績 3% 區：進場滿 7 天落在本期

# 公式裡的分母。總表 F2 就是這個數字，Eda 的每一條公式都寫死它
_THRESHOLD = Decimal(20000)
_THREE_PCT = Decimal("0.03")

# MT 扣帳用的係數跟紅利係數是兩套。實測 283 列裡 276 列符合這張對照表，
# 另外 7 列（同一批合約在相鄰兩週分別用 17 與 20）是 Eda 手打的不一致 ——
# 多數決取這套，差異由驗收測試列成已知差異釘住，等 Eda 回覆再改。
_MT_COEFFICIENT = {Decimal(20): Decimal(20)}
_MT_COEFFICIENT_FALLBACK = Decimal(17)

# 台幣欄位。其餘金額欄（mt_debit）是美元
TWD_FIELDS = frozenset({"bonus", "bonus_3pct", "bonus_3pct_third", "entry_cost", "subtotal"})


@dataclass(frozen=True)
class PayoutLine:
    """某一張合約在這一期要發的錢。

    key 由呼叫端決定要放什麼：路由層放 contract.id，測試放來源檔的列號。
    產生器自己不認識資料庫。
    """

    key: Any
    section: str
    payout_date: date
    # 台幣（micros）。條件不成立時是 None，不是 0 —— 跟來源檔的空白對應
    bonus: int | None
    bonus_3pct: int | None
    bonus_3pct_third: int | None
    entry_cost: int | None
    subtotal: int
    # 美元（micros）
    mt_debit: int | None
    # 這一次實際用的值。覆寫生效後它跟 contract.fx_rate 不同，而發出去的錢
    # 是照這個算的 —— 不存就再也說不清當時是用什麼算的
    used_fx_rate: str
    used_rate_coefficient: str | None


@dataclass(frozen=True)
class Blocked:
    """這一列本來該發，但算不出來，所以擋住不發。

    擋住而不是當成 0：發 0 元跟「這筆有問題」在報表上長得一樣，而後者需要人去看。
    """

    key: Any
    section: str
    payout_date: date
    reason: str


@dataclass(frozen=True)
class Report:
    period_start: date
    period_end: date
    rule_version: str
    lines: list[PayoutLine]
    blocked: list[Blocked]


def add_months(day: date, months: int) -> date:
    """月底往後推月份時夾到當月最後一天（1/31 + 1 個月 = 2/28）。"""
    index = day.month - 1 + months
    year = day.year + index // 12
    month = index % 12 + 1
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def payout_date(day_of_month: int, period_start: date, period_end: date) -> date | None:
    """紅利日 N 號在這一期實際落在哪一天；不在這一期就是 None。

    **當月沒有那個號數時落在當月最後一天**（11 月沒有 31 號 → 11/30 補發）。
    漏掉這條，`20261128-20261204` 那一期會少掉 6 列 31 號的合約。
    """
    current = period_start
    while current <= period_end:
        last_day = calendar.monthrange(current.year, current.month)[1]
        if current.day == day_of_month or (day_of_month > last_day and current.day == last_day):
            return current
        current += timedelta(days=1)
    return None


def _decimal_or_none(text: object) -> Decimal | None:
    """匯率與係數存的是原文字串，解不出數字是正常資料（總表列 86 的 HKD7.83651）。"""
    if text is None or (isinstance(text, str) and not text.strip()):
        return None
    try:
        return Decimal(str(text).strip())
    except (ArithmeticError, ValueError):
        return None


def _twd(value: Decimal) -> int:
    """台幣金額一律進位到元再轉 micros。

    來源檔的紅利欄就是整數元（公式外面包著 ROUND）。保留小數的話，同一期的
    合計會跟 Eda 的對不起來，而對帳正是這份報表存在的理由。

    進位方式要明寫：Decimal 的預設 context 是 ROUND_HALF_EVEN，4962.5 會變成
    4962 而不是 Excel 的 4963 —— 一期差幾塊錢，而且每次差的列都不一樣。
    """
    return quantize_micros(value.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _exact(value: Decimal) -> int:
    """不進位，照算出來的值存。

    總表的公式說了算：J 紅利與 L 3%/3 包著 ROUND，K 業績3% 與 M 進場耗損
    **沒有**，MT 扣帳本來就帶 .5 與 .25（17×30×2500/20000 = 63.75）。
    """
    return quantize_micros(value)


def _effective(row: Mapping[str, Any], field: str) -> str | None:
    """人工覆寫優先，沒填才用檔案裡的值。"""
    override = row.get(f"override_{field}")
    if override is not None and str(override).strip():
        return str(override).strip()
    value = row.get(field)
    return None if value is None else str(value)


def _amount_usd(row: Mapping[str, Any]) -> Decimal | None:
    """這一列要拿來算的美元金額。人工指定優先，與匯率、係數同一條規則。

    兩欄都沒有時回 None，由呼叫端擋下來 —— 金額那一格可能是 'HK30'（港幣，
    原文在 amount_raw），倍數不猜，發錯的錢收不回來。
    """
    raw = row.get("override_amount_usd")
    if raw is None:
        raw = row.get("amount_usd")
    if raw is None:
        return None
    try:
        return from_micros(int(raw))
    except (MoneyError, TypeError, ValueError):
        return None


def _bonus_line(row, *, key, due, amount, fx, coefficient, days) -> PayoutLine:
    """紅利區的一列。"""
    bonus = _twd(coefficient * days * fx * amount / _THRESHOLD)
    # 3%/3 是分三個月攤的業績獎金，從紅利裡扣。進場滿三個月之後就不扣了 ——
    # 比較基準是這一列自己的發放日，不是這一期的任何一天（實測 2026-09-14
    # 進場那列在 12/15 發放時還扣得到，12/18 發放的 08-17 那列就扣不到）
    deduct = None
    if due <= add_months(row["trade_date"] + timedelta(days=1), 3):
        deduct = _twd(amount * fx * _THREE_PCT / 3)
    mt = _MT_COEFFICIENT.get(coefficient, _MT_COEFFICIENT_FALLBACK)
    return PayoutLine(
        key=key, section=BONUS, payout_date=due,
        bonus=bonus, bonus_3pct=None, bonus_3pct_third=deduct, entry_cost=None,
        subtotal=bonus - (deduct or 0),
        mt_debit=_exact(mt * 30 * amount / _THRESHOLD),
        used_fx_rate=str(fx), used_rate_coefficient=str(coefficient),
    )


def _perf3_line(row, *, key, due, amount, fx) -> PayoutLine:
    """業績 3% 區的一列。這一區沒有紅利，也沒有 MT 扣帳 —— 來源檔那兩格是空的。

    **payout_date 一定落在本期內**（這裡是進場滿 7 天那一天）。2026-12-29 曾
    改成放入金日，想讓它對照總表 A 欄 —— 結果每一筆業績列的日期都掉到期間
    之前：「12/05～12/11 這一期怎麼會有 12/04」。入金日在畫面的「進場日期」
    那一欄本來就看得到，不需要第二個地方放它。
    """
    three_pct = _exact(amount * fx * _THREE_PCT)
    cost = _exact(amount / _THRESHOLD * fx * 30)
    return PayoutLine(
        key=key, section=PERF3, payout_date=due,
        bonus=None, bonus_3pct=three_pct, bonus_3pct_third=None, entry_cost=cost,
        subtotal=three_pct - cost, mt_debit=None,
        used_fx_rate=str(fx), used_rate_coefficient=None,
    )


def generate(
    contracts: Iterable[Mapping[str, Any]],
    *,
    period_start: date,
    period_end: date,
    key_field: str = "id",
) -> Report:
    """這一期要發的每一列。

    篩選是兩條互不相干的線，不是一個 where：

    1. **紅利區** —— 紅利日號數落在本期（含月底補發），而且發放日離進場日
       至少一個月。進場當月那一次不發紅利，它走業績區。
    2. **業績 3% 區** —— 進場滿 7 天那一天落在本期。

    狀態列（出金／平倉／周年(已平倉)）兩區都不進：來源檔裡它們的紅利欄本來
    就是空的。
    """
    lines: list[PayoutLine] = []
    blocked: list[Blocked] = []

    for row in contracts:
        entry = row.get("trade_date")
        day_of_month = row.get("bonus_day_of_month")
        if entry is None or day_of_month is None:
            continue

        key = row.get(key_field)
        amount = _amount_usd(row)
        fx = _decimal_or_none(_effective(row, "fx_rate"))

        # 業績 3%：進場滿 7 天的那一天
        matured = entry + timedelta(days=7)
        if period_start <= matured <= period_end:
            if amount is None or fx is None:
                blocked.append(Blocked(
                    key, PERF3, matured,
                    _why(amount, fx, None, None, row.get("amount_raw")),
                ))
            else:
                lines.append(_perf3_line(row, key=key, due=matured, amount=amount, fx=fx))

        due = payout_date(day_of_month, period_start, period_end)
        if due is None or due < add_months(entry, 1):
            continue

        coefficient = _decimal_or_none(_effective(row, "rate_coefficient"))
        days = row.get("bonus_days")
        if amount is None or fx is None or coefficient is None or days is None:
            blocked.append(Blocked(
                key, BONUS, due,
                _why(amount, fx, coefficient, days, row.get("amount_raw")),
            ))
            continue
        lines.append(_bonus_line(
            row, key=key, due=due, amount=amount, fx=fx,
            coefficient=coefficient, days=Decimal(days),
        ))

    lines.sort(key=lambda line: (line.section, line.payout_date, str(line.key)))
    blocked.sort(key=lambda item: (item.section, item.payout_date, str(item.key)))
    return Report(period_start, period_end, RULE_VERSION, lines, blocked)


def _why(amount, fx, coefficient, days, amount_raw=None) -> str:
    """擋下來的原因要講得出是哪一欄，不然操作者沒辦法去修。"""
    reasons = []
    if amount is None:
        # 「金額是空的」會讓人跑去看一格其實有字的格子。原文帶出來，
        # 操作者一眼就知道要去指定美元金額而不是去找 Eda 補資料
        reasons.append(
            f"金額不是美元（{amount_raw}，可在合約上人工指定美元金額）"
            if amount_raw else "金額是空的"
        )
    if fx is None:
        reasons.append("匯率不是數字（可在合約上人工指定匯率）")
    if coefficient is None:
        reasons.append("係數不是數字")
    if days is None:
        reasons.append("天數是空的")
    return "；".join(reasons)
