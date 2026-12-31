"""統計頁。

**期間是每一張卡自己的**，不是頁首一組管全部（Robert 決定，2026-12-30）：要比
「這個月的出金組成 vs 上一季的客戶排行」時，共用一組日期就得來回切，兩邊永遠
看不到同一個畫面。所以每張卡各帶一組 query 參數（flows.from／flows.to…），改
日期只重畫那一塊。

網址帶著全部五組參數是刻意的：整頁重整、分享連結都要回到同一個畫面。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request

from app import charts, stats
from app.auth import DbSession, require_perm
from app.models import User
from app.web import render

router = APIRouter()

# 卡片的順序就是畫面上的順序
PANELS = ("kpi", "flows", "breakdown", "monthly", "ranking", "growth", "payouts")
# 發放排行看哪一欄由卡上的下拉決定，預設紅利
SHOW_FIELDS = {"bonus": "紅利", "bonus_3pct": "業績3%"}
# 月度對比預設整年：它要比的是月跟月之間，給它單一月份就只剩一根長條
YEAR_PANELS = frozenset({"monthly"})
# 累積成長預設吃全部資料：累積曲線切成一個月只剩一小段斜線，看不出成長
ALL_PANELS = frozenset({"growth"})


@dataclass
class Panel:
    """一張卡要印的東西。模板只負責擺，不做判斷。"""

    name: str
    start: date
    end: date
    warn: str = ""
    show: str = ""            # 有下拉的卡才用得到
    choices: tuple = ()
    svg: str = ""
    tiles: list[tuple[str, str, str]] = field(default_factory=list)
    headers: tuple[str, ...] = ()
    rows: list[tuple] = field(default_factory=list)
    note: str = ""


def _as_date(raw: str | None) -> date | None:
    """讀不出來回 None（不是錯誤）—— 網址被手改過不該整頁壞掉。"""
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _month_bounds(day: date) -> tuple[date, date]:
    first = day.replace(day=1)
    nxt = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    return first, nxt - timedelta(days=1)


def _defaults(session) -> dict[str, tuple[date, date]]:
    """沒帶參數時每張卡看哪一段。

    基準是**資料的最後一天**而不是今天：總表落後一個月的時候，用今天會開出
    一張全空的圖，而那不是「這個月沒進出」，是資料還沒匯進來。
    """
    first, last = stats.data_range(session)
    if last is None:
        last = date.today()
    month_start, month_end = _month_bounds(last)
    year = (date(last.year, 1, 1), date(last.year, 12, 31))
    whole = (first or month_start, last)
    out = {}
    for name in PANELS:
        if name in ALL_PANELS:
            out[name] = whole
        elif name in YEAR_PANELS:
            out[name] = year
        else:
            out[name] = (month_start, month_end)
    return out


def _quick_ranges(session) -> list[tuple[str, date, date]]:
    """快捷鈕。基準跟預設值一樣是資料的最後一天，不是今天 —— 兩者不同月時，
    按「本月」會跳到一張空圖，而人會以為是這個月沒進出。"""
    _, last = stats.data_range(session)
    if last is None:
        last = date.today()
    month_start, month_end = _month_bounds(last)
    prev_start, prev_end = _month_bounds(month_start - timedelta(days=1))
    quarter_start = date(last.year, (last.month - 1) // 3 * 3 + 1, 1)
    return [
        ("本月", month_start, month_end),
        ("上月", prev_start, prev_end),
        ("本季", quarter_start, month_end),
        ("全年", date(last.year, 1, 1), date(last.year, 12, 31)),
    ]


def _range(params, name: str, fallback: tuple[date, date]) -> tuple[date, date, str]:
    start = _as_date(params.get(f"{name}.from")) or _as_date(params.get("from")) or fallback[0]
    end = _as_date(params.get(f"{name}.to")) or _as_date(params.get("to")) or fallback[1]
    # 日期反了是打字打錯，不是「這段沒資料」—— 講出來，不要畫一張空圖
    return start, end, "起訖日反了" if start > end else ""


def _money_rows(rows: list[tuple[stats.Bucket, stats.Flow]]) -> list[tuple]:
    return [
        (b.label, charts.money(f.inflow), charts.money(f.outflow),
         charts.money(f.mt_debit), charts.money(f.inflow - f.outflow))
        for b, f in rows
    ]


def build_panel(session, name: str, start: date, end: date, warn: str = "",
                show: str = "") -> Panel:
    """一張卡的全部內容。整頁與 partial 走同一條路，不會有兩種長相。"""
    panel = Panel(name=name, start=start, end=end, warn=warn)
    if name == "payouts":
        panel.show = show if show in SHOW_FIELDS else next(iter(SHOW_FIELDS))
        panel.choices = tuple(SHOW_FIELDS.items())
    if warn:
        return panel

    covered = stats.covered_through(session)
    if name == "kpi":
        total = stats.summary(session, start, end)
        opening = stats.opening_balance(session, start)
        closing_end = min(end, covered) if covered else start - timedelta(days=1)
        closing = opening
        if closing_end >= start:
            settled = stats.summary(session, start, closing_end)
            closing = opening + settled.inflow - settled.outflow
        panel.tiles = [
            ("期間入金", charts.money(total.inflow), f"{total.contracts} 張合約進場"),
            ("期間出金", charts.money(total.outflow),
             f"涵蓋至 {covered:%m/%d}" if covered and end > covered else "整段已結算"),
            ("MT 扣帳", charts.money(total.mt_debit), "不計入剩餘金額"),
            ("期末剩餘", charts.money(closing), f"期初 {charts.money(opening)}"),
        ]
        # 出金與入金各有各的「沒算進來」，兩種可能同時發生 —— 只講一種的話，
        # 另一種的差額就變成查不出來的錢
        notes = []
        if total.unconvertible:
            notes.append(f"有 {total.unconvertible} 列的匯率換不回美元（例如人工標記的"
                         f" HKD7.83651），那些錢沒有算進期間出金。")
        if total.unpriced:
            notes.append(f"有 {total.unpriced} 列的金額不是美元（例如 HK30），"
                         f"在合約上指定美元金額之前不會算進期間入金。")
        panel.note = " ".join(notes)
        return panel

    if name == "ranking":
        rows = stats.ranking(session, start, end)
        panel.svg = charts.ranking(rows)
        panel.headers = ("客戶", "客戶編號", "入金", "出金", "淨額")
        panel.rows = [(r.name, r.code or "—", charts.money(r.inflow),
                       charts.money(r.outflow), charts.money(r.inflow - r.outflow))
                      for r in rows]
        return panel

    if name == "payouts":
        label = SHOW_FIELDS[panel.show]
        rows = stats.payout_ranking(session, start, end, panel.show)
        panel.svg = charts.payout_rank(rows, label)
        panel.headers = ("客戶", "客戶編號", label)
        panel.rows = [(r.name, r.code or "—", charts.money(r.amount)) for r in rows]
        if covered and end > covered:
            panel.note = f"{covered:%m/%d} 之後還沒產生週表，這張只算到那裡。"
        return panel

    if name == "growth":
        grain = stats.grain_for(start, end)
        rows = stats.cumulative(session, start, end, grain)
        panel.svg = charts.growth(rows, grain)
        panel.headers = ("期間", "累積入金", "累積出金", "剩餘金額")
        panel.rows = [(b.label, charts.money(cin), charts.money(cout),
                       charts.money(cin - cout)) for b, cin, cout in rows]
        if covered and end > covered:
            panel.note = f"{covered:%m/%d} 之後還沒產生週表，曲線只畫到那裡。"
        return panel

    if name == "monthly":
        rows = stats.series(session, start, end, stats.MONTH)
        panel.svg = charts.monthly(rows)
        panel.headers = ("月份", "入金", "出金", "MT扣帳", "淨額")
        panel.rows = _money_rows(rows)
        return panel

    if name == "breakdown":
        # 截到最後一個有週表的日子：跨進未結算區的那一根只有半週的錢，標籤卻
        # 寫整週，對帳的人會以為那一週少發
        stop = min(end, covered) if covered else None
        if stop is None or stop < start:
            panel.svg = charts.breakdown([])
            return panel
        grain = stats.WEEK if (stop - start).days + 1 <= 140 else stats.MONTH
        rows = stats.series(session, start, stop, grain)
        panel.svg = charts.breakdown(rows)
        panel.headers = ("期間",) + stats.PART_LABELS + ("實際出金",)
        panel.rows = [
            (b.label, charts.money(f.parts[0]), charts.money(f.parts[1]),
             "−" + charts.money(f.parts[2]), "−" + charts.money(f.parts[3]),
             charts.money(f.outflow))
            for b, f in rows if f.outflow > 0
        ]
        if stop < end:
            panel.note = f"{stop:%m/%d} 之後還沒產生週表，這張只畫到那裡。"
        return panel

    grain = stats.grain_for(start, end)
    rows = stats.series(session, start, end, grain)
    balance, opening = stats.balance_series(session, start, end, rows)
    panel.svg = charts.flows(rows, balance, opening, covered, grain)
    panel.headers = ("期間", "入金", "出金", "MT扣帳", "淨額")
    panel.rows = _money_rows(rows)
    if covered and end > covered:
        panel.note = (f"{covered + timedelta(days=1):%m/%d} 起尚未產生週表 —— "
                      f"出金與剩餘金額不是 0，是未知。")
    return panel


@router.get("/stats")
async def show_stats(
    request: Request, session: DbSession,
    user: Annotated[User, Depends(require_perm("data.view"))],
):
    defaults = _defaults(session)
    panels = []
    for name in PANELS:
        start, end, warn = _range(request.query_params, name, defaults[name])
        show = request.query_params.get(f"{name}.show", "")
        panels.append(build_panel(session, name, start, end, warn, show))
    first, last = stats.data_range(session)
    return render(request, "data/stats.html", {
        "user": user,
        "panels": {p.name: p for p in panels},
        "quick": _quick_ranges(session),
        # 日期欄位的 min/max：挑到沒有資料的年份只會看到空圖
        "data_first": first, "data_last": last,
    })


@router.get("/stats/panel/{name}")
async def show_panel(
    name: str, request: Request, session: DbSession,
    user: Annotated[User, Depends(require_perm("data.view"))],
):
    """改日期時只重畫那一張卡。整頁重畫會讓其他卡的捲動位置跳掉。"""
    if name not in PANELS:
        name = "flows"
    start, end, warn = _range(request.query_params, name, _defaults(session)[name])
    show = request.query_params.get("show", "")
    return render(request, "data/_stats_panel.html",
                  {"user": user,
                   "panel": build_panel(session, name, start, end, warn, show)})
