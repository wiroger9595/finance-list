"""已匯入資料的檢視頁：合約（總表）與期間發放（週表）。

跟 /imports 的預覽頁是兩回事 —— 那邊看的是「還沒確認的某一批」，這裡看的是
「已經收進來的全部資料」，跨批次。

篩選條件由 CONTRACT_FILTERS / PERIOD_FILTERS 這兩份欄位定義產生 —— 加一個
欄位就多一個控制項，模板不用動。條件的比對只在後端做一次：前端的即時篩選是
把條件送回來重畫表格，不是自己再寫一套比對。
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.auth import CurrentUser, DbSession
from app.exporting import to_csv, to_xlsx
from app.models import BonusPeriod, Contract
from app.table_filters import FilterField, apply_filters, parse_values
from app.web import flash, render

router = APIRouter()

# 一頁最多畫幾列。與預覽頁同一個精神：畫面有上限，但要講出來還有多少沒畫
LIST_LIMIT = 500
# 匯出不受畫面上限限制 —— 匯出的目的就是把全部帶走
EXPORT_LIMIT = 50_000

CONTRACT_COLUMNS = [
    ("trade_date", "進場日期"), ("buy_account", "買入帳號"), ("sell_account", "賣出帳號"),
    ("client_name", "姓名"), ("amount_usd", "金額(US$)"), ("fx_rate", "匯率"),
]
CONTRACT_MONEY = {"amount_usd"}

PERIOD_COLUMNS = [
    ("period_start", "期間起"), ("period_end", "期間迄"), ("trade_date", "進場日期"),
    ("buy_account", "買入帳號"), ("client_name", "姓名"), ("amount_usd", "金額(US$)"),
    ("bonus", "紅利"), ("bonus_7day", "7 日內紅利"), ("bonus_3pct", "三趴紅利"),
    ("entry_cost", "進場耗損"), ("subtotal", "小計"), ("mt_debit", "MT扣帳"),
]
PERIOD_MONEY = {"amount_usd", "bonus", "bonus_7day", "bonus_3pct",
                "entry_cost", "subtotal", "mt_debit"}

# 兩頁的篩選欄位。控制項由這份定義產生，加一欄就多一個控制項，模板不用動。
CONTRACT_FILTERS = [
    FilterField("q", "帳號或姓名", "text", ("buy_account", "client_name")),
    FilterField("sell_account", "賣出帳號", "text", ("sell_account",)),
    FilterField("trade_date", "進場日期", "date_range", ("trade_date",)),
    FilterField("amount_usd", "金額(US$)", "money_range", ("amount_usd",)),
    FilterField("fx_rate", "匯率", "number_range", ("fx_rate",)),
    FilterField("bonus_day", "紅利日", "select", ("bonus_day",)),
]

PERIOD_FILTERS = CONTRACT_FILTERS + [
    FilterField("period_start", "期間", "select", ("period_start",)),
    FilterField("bonus", "紅利", "money_range", ("bonus",)),
    FilterField("subtotal", "小計", "money_range", ("subtotal",)),
]

_MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv; charset=utf-8",
}


def _export(rows, columns, money_fields, *, fmt: str, stem: str) -> Response:
    body = to_xlsx(rows, columns, money_fields) if fmt == "xlsx" else to_csv(
        rows, columns, money_fields
    )
    return Response(
        content=body,
        media_type=_MEDIA_TYPES[fmt],
        headers={"content-disposition": f'attachment; filename="{stem}.{fmt}"'},
    )


def _bonus_day_options(session) -> list[str]:
    return list(
        session.scalars(select(Contract.bonus_day).distinct().order_by(Contract.bonus_day)).all()
    )


def _table_template(request: Request, full: str, partial: str) -> str:
    """即時篩選只要表格那一塊，整頁重畫會讓游標跳掉。"""
    return partial if "partial" in request.query_params else full


def _contracts_query(raw):
    """列表、匯出與即時篩選共用同一份條件，不會有「畫面跟匯出對不起來」。"""
    values, errors = parse_values(CONTRACT_FILTERS, raw)
    stmt = apply_filters(select(Contract), CONTRACT_FILTERS, values, Contract)
    return stmt.order_by(Contract.trade_date.desc(), Contract.buy_account), errors


@router.get("/contracts")
async def list_contracts(request: Request, session: DbSession, user: CurrentUser):
    stmt, errors = _contracts_query(request.query_params)
    rows = session.scalars(stmt.limit(LIST_LIMIT)).all()
    context = {
        "rows": rows, "fields": CONTRACT_FILTERS, "errors": errors,
        "values": dict(request.query_params),
        "options": {"bonus_day": _bonus_day_options(session)},
        "limit": LIST_LIMIT, "truncated": len(rows) == LIST_LIMIT,
        "export_path": "/contracts/export", "user": user,
    }
    return render(
        request,
        _table_template(request, "data/contracts.html", "data/_contracts_table.html"),
        context,
    )


@router.get("/contracts/export")
async def export_contracts(
    request: Request, session: DbSession, user: CurrentUser, format: str = "xlsx"
):
    if format not in _MEDIA_TYPES:
        flash(request, f"不支援的匯出格式「{format}」。", "error")
        return RedirectResponse("/contracts", status_code=303)

    stmt, _ = _contracts_query(request.query_params)
    rows = session.scalars(stmt.limit(EXPORT_LIMIT)).all()
    return _export(
        [
            {
                "trade_date": c.trade_date, "buy_account": c.buy_account,
                "sell_account": c.sell_account, "client_name": c.client_name,
                "amount_usd": c.amount_usd, "fx_rate": c.fx_rate,
                "bonus_day": c.bonus_day,
            }
            for c in rows
        ],
        CONTRACT_COLUMNS, CONTRACT_MONEY, fmt=format, stem="contracts",
    )


def _periods_query(raw):
    values, errors = parse_values(PERIOD_FILTERS, raw)
    stmt = (
        select(BonusPeriod)
        .join(Contract, BonusPeriod.contract_id == Contract.id)
        # 一次把合約撈進來：期間發放本身只有金額，看不出是誰的
        .options(joinedload(BonusPeriod.contract))
    )
    stmt = apply_filters(stmt, PERIOD_FILTERS, values, (BonusPeriod, Contract))
    return stmt.order_by(BonusPeriod.period_start.desc(), Contract.trade_date.desc()), errors


@router.get("/periods")
async def list_periods(request: Request, session: DbSession, user: CurrentUser):
    stmt, errors = _periods_query(request.query_params)
    rows = session.scalars(stmt.limit(LIST_LIMIT)).all()
    context = {
        "rows": rows, "fields": PERIOD_FILTERS, "errors": errors,
        "values": dict(request.query_params),
        "options": {
            "period_start": session.scalars(
                select(BonusPeriod.period_start).distinct()
                .order_by(BonusPeriod.period_start.desc())
            ).all(),
            "bonus_day": _bonus_day_options(session),
        },
        "limit": LIST_LIMIT, "truncated": len(rows) == LIST_LIMIT,
        "export_path": "/periods/export", "user": user,
    }
    return render(
        request,
        _table_template(request, "data/periods.html", "data/_periods_table.html"),
        context,
    )


@router.get("/periods/export")
async def export_periods(
    request: Request, session: DbSession, user: CurrentUser, format: str = "xlsx"
):
    if format not in _MEDIA_TYPES:
        flash(request, f"不支援的匯出格式「{format}」。", "error")
        return RedirectResponse("/periods", status_code=303)

    stmt, _ = _periods_query(request.query_params)
    rows = session.scalars(stmt.limit(EXPORT_LIMIT)).all()
    return _export(
        [
            {
                "period_start": p.period_start, "period_end": p.period_end,
                "trade_date": p.contract.trade_date, "buy_account": p.contract.buy_account,
                "client_name": p.contract.client_name, "amount_usd": p.contract.amount_usd,
                "bonus": p.bonus, "bonus_7day": p.bonus_7day, "bonus_3pct": p.bonus_3pct,
                "entry_cost": p.entry_cost, "subtotal": p.subtotal, "mt_debit": p.mt_debit,
                "bonus_day": p.contract.bonus_day,
            }
            for p in rows
        ],
        PERIOD_COLUMNS, PERIOD_MONEY, fmt=format, stem="periods",
    )
