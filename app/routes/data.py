"""已匯入資料的檢視頁：合約（總表）與期間發放（週表）。

跟 /imports 的預覽頁是兩回事 —— 那邊看的是「還沒確認的某一批」，這裡看的是
「已經收進來的全部資料」，跨批次。

篩選條件由 CONTRACT_FILTERS / PERIOD_FILTERS 這兩份欄位定義產生 —— 加一個
欄位就多一個控制項，模板不用動。條件的比對只在後端做一次：前端的即時篩選是
把條件送回來重畫表格，不是自己再寫一套比對。
"""

from __future__ import annotations

from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app import crm, exports
from app.auth import DbSession, require_perm
from app.exporting import to_csv, to_xlsx
from app.money import format_usd
from app.models import BonusPeriod, Contract, User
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

# 匯出狀態。兩頁都有，但各自解析到自己那張表的 export_file_name ——
# 週表的 models 是 (BonusPeriod, Contract)，先找到的是 BonusPeriod 的那一欄。
EXPORTED_YES, EXPORTED_NO = "yes", "no"

# 匯出狀態。條件自己組（kind="custom"）：「出過沒」要看 export_line，而且要
# 帶上目前選的金額欄 —— 小計出過不代表 MT 扣帳出過，看來源列上那個欄位會
# 把另一個金額欄該出的列整批濾掉。
EXPORTED_FILTER = FilterField(
    "exported", "匯出狀態", "custom", (),
    choices=((EXPORTED_NO, "尚未匯出"), (EXPORTED_YES, "已匯出")),
)

# 兩頁的篩選欄位。控制項由這份定義產生，加一欄就多一個控制項，模板不用動。
_SHARED_FILTERS = [
    FilterField("q", "帳號或姓名", "text", ("buy_account", "client_name")),
    FilterField("sell_account", "賣出帳號", "text", ("sell_account",)),
    FilterField("trade_date", "進場日期", "date_range", ("trade_date",)),
    FilterField("amount_usd", "金額(US$)", "money_range", ("amount_usd",)),
    FilterField("fx_rate", "匯率", "number_range", ("fx_rate",)),
    FilterField("bonus_day", "紅利日", "select", ("bonus_day",)),
]

CONTRACT_FILTERS = _SHARED_FILTERS + [EXPORTED_FILTER]

# 選「尚未匯出」之後再匯出，出過的那些就自動不會再出現在檔裡
PERIOD_FILTERS = _SHARED_FILTERS + [
    FilterField("period_start", "期間", "select", ("period_start",)),
    FilterField("bonus", "紅利", "money_range", ("bonus",)),
    FilterField("subtotal", "小計", "money_range", ("subtotal",)),
    EXPORTED_FILTER,
]

_MEDIA_TYPES = {
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "csv": "text/csv; charset=utf-8",
}


def _download(body: bytes, *, fmt: str, file_name: str) -> Response:
    """檔名由 export_record 決定，對得回 /exports 那一筆。"""
    return Response(
        content=body,
        media_type=_MEDIA_TYPES[fmt],
        headers={"content-disposition": f'attachment; filename="{file_name}"'},
    )


class _Rejected(Exception):
    """這次匯出不能進行下去，訊息已經 flash 給使用者了。"""


def _query_url(request: Request, path: str) -> str:
    """同一個網址換一條路徑，篩選條件照帶。"""
    query = request.url.query
    return f"{path}?{query}" if query else path


def _back(request: Request, path: str) -> RedirectResponse:
    """導回時帶著原本的篩選條件，不然操作者得重設一次才能再試。"""
    return RedirectResponse(_query_url(request, path), status_code=303)


def _with(request: Request, path: str, **params) -> str:
    """目前的條件再加上幾個。確認頁的「排除已匯出」就是加 exported=no。"""
    merged = dict(request.query_params)
    merged.update(params)
    return f"{path}?{urlencode(merged)}"


def _apply_exported(stmt, values, id_column, *, source_kind: str, amount_field: str | None):
    """套用「出過沒」。認不得的值一律不篩，不要讓人以為自己篩掉了什麼。"""
    choice = values.get("exported")
    if choice not in (EXPORTED_YES, EXPORTED_NO):
        return stmt
    done = id_column.in_(
        exports.exported_ids(source_kind=source_kind, amount_field=amount_field)
    )
    return stmt.where(done if choice == EXPORTED_YES else ~done)


def _chosen_amount_field(raw) -> str:
    field = raw.get("amount_field") or crm.DEFAULT_AMOUNT_FIELD
    return field if field in crm.AMOUNT_FIELDS else crm.DEFAULT_AMOUNT_FIELD


def _filter_values(raw) -> dict[str, str]:
    """留痕用的篩選條件。

    format 與 amount_field 在 detail 裡單獨記了，partial 是畫面自己的事，
    三個都不是篩選條件。
    """
    skip = ("format", "partial", "amount_field")
    return {key: value for key, value in raw.items() if key not in skip}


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
    # 總表匯出沒有金額欄的概念
    stmt = _apply_exported(
        stmt, values, Contract.id, source_kind=exports.CONTRACT, amount_field=None
    )
    return stmt.order_by(Contract.trade_date.desc(), Contract.buy_account), errors


@router.get("/contracts")
async def list_contracts(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("data.view"))]):
    stmt, errors = _contracts_query(request.query_params)
    rows = session.scalars(stmt.limit(LIST_LIMIT)).all()
    context = {
        "rows": rows, "fields": CONTRACT_FILTERS, "errors": errors,
        "values": dict(request.query_params),
        "options": {"bonus_day": _bonus_day_options(session)},
        "limit": LIST_LIMIT, "truncated": len(rows) == LIST_LIMIT,
        "export_path": "/contracts/export", "user": user,
        "exported_map": exports.exported_lookup(
            session, source_kind=exports.CONTRACT, source_ids=[r.id for r in rows]
        ),
    }
    return render(
        request,
        _table_template(request, "data/contracts.html", "data/_contracts_table.html"),
        context,
    )


def _changed_since_preview(
    request: Request,
    expected_rows: int | None,
    actual_rows: int,
    expected_net: int | None = None,
    actual_net: int | None = None,
) -> bool:
    """確認頁看到的，跟現在要產出的，是不是同一批。

    兩次查詢之間可能有人完成了一次匯入。操作者核對過「120 筆、US$ 35,000」
    才按下確認，產出的卻是 135 筆 —— 而這是要上傳 CRM 的錢。不一致就擋下來
    重看一次，不要默默產一份沒人核對過的檔。
    """
    if expected_rows is None:
        return False
    if expected_rows == actual_rows and (expected_net is None or expected_net == actual_net):
        return False
    flash(
        request,
        f"資料在你確認之前變了（確認頁是 {expected_rows} 筆，現在是 {actual_rows} 筆），"
        "已取消匯出，請重新核對。",
        "error",
    )
    return True


def _net_micros(movements) -> int:
    """這批的淨額：入帳加、出帳減。

    金額本身一律是正數（方向由 direction 表示），所以直接加總會得到毛額 ——
    一批有進有出的批次，毛額不是任何人在意的數字。
    """
    return sum(
        m.amount_micros if m.direction == crm.CREDIT else -m.amount_micros for m in movements
    )


def _display_cell(value, key: str, money_fields: set[str]):
    """確認頁的一格。金額還原成元，其餘原樣。"""
    if value is None:
        return None
    return format_usd(value) if key in money_fields else value


def _contract_rows(rows) -> list[dict]:
    return [
        {
            "trade_date": c.trade_date, "buy_account": c.buy_account,
            "sell_account": c.sell_account, "client_name": c.client_name,
            "amount_usd": c.amount_usd, "fx_rate": c.fx_rate,
            "bonus_day": c.bonus_day,
        }
        for c in rows
    ]


def _prepare_contracts(request: Request, session, *, format: str):
    """總表匯出要用的資料。與週表那邊同樣是純讀取，不寫任何東西。"""
    if format not in _MEDIA_TYPES:
        flash(request, f"不支援的匯出格式「{format}」。", "error")
        raise _Rejected

    stmt, _ = _contracts_query(request.query_params)
    rows = session.scalars(stmt.limit(EXPORT_LIMIT)).all()
    if not rows:
        flash(request, "目前的篩選條件下沒有合約可以匯出。", "error")
        raise _Rejected
    return rows, len(rows) == EXPORT_LIMIT


@router.get("/contracts/export")
async def preview_contracts_export(
    request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("export.preview"))], format: str = "xlsx"
):
    """總表的確認頁。與週表同一套：看過才產檔，離開不留痕跡。"""
    try:
        rows, truncated = _prepare_contracts(request, session, format=format)
    except _Rejected:
        return _back(request, "/contracts")

    seen = exports.exported_lookup(
        session, source_kind=exports.CONTRACT, source_ids=[c.id for c in rows]
    )
    already = [(c, seen[c.id]) for c in rows if c.id in seen]
    return render(
        request,
        "data/export_preview.html",
        {
            "user": user,
            "subtitle": f"總表 · {format}",
            "back_url": _query_url(request, "/contracts"),
            "back_label": "總表",
            "action_url": _query_url(request, "/contracts/export"),
            "exclude_url": _with(request, "/contracts/export", exported="no"),
            "form_fields": [("format", format), ("expected_rows", len(rows))],
            "summary": [
                ("內容", "合約資料（給人看的報表，不是 CRM 出入金檔）"),
                ("筆數", len(rows)),
                ("格式", format),
            ],
            "columns": [label for _, label in CONTRACT_COLUMNS],
            # 金額要格式化才看得懂：DB 存的是 micros，直接印會是 100000000000。
            # 確認頁的用途就是讓人核對金額，這一欄印錯等於整個關卡失效
            "preview_rows": [
                [_display_cell(row.get(key), key, CONTRACT_MONEY) for key, _ in CONTRACT_COLUMNS]
                for row in _contract_rows(rows[:20])
            ],
            "row_count": len(rows),
            "problems": [],
            "problem_count": 0,
            "already": [
                (f"{c.buy_account}　{c.trade_date}", code, file_name)
                for c, (code, file_name) in already[:20]
            ],
            "already_count": len(already),
            "truncated": truncated,
            "export_limit": EXPORT_LIMIT,
            "already_warning": "這些合約的資料先前已經匯出過一次。這份是給人看的報表，"
                               "不會上傳 CRM，所以重複匯出不會造成重複入帳 —— "
                               "但客戶姓名與帳號會再被帶出去一次。",
        },
    )


@router.post("/contracts/export")
async def export_contracts(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("export.run"))],
    format: Annotated[str, Form()] = "xlsx",
    expected_rows: Annotated[int | None, Form()] = None,
):
    try:
        rows, truncated = _prepare_contracts(request, session, format=format)
    except _Rejected:
        return _back(request, "/contracts")

    if _changed_since_preview(request, expected_rows, len(rows)):
        return RedirectResponse(_query_url(request, "/contracts/export"), status_code=303)

    body = (
        to_xlsx(_contract_rows(rows), CONTRACT_COLUMNS, CONTRACT_MONEY)
        if format == "xlsx"
        else to_csv(_contract_rows(rows), CONTRACT_COLUMNS, CONTRACT_MONEY)
    )
    try:
        record = exports.record_export(
            session,
            actor=user.username,
            kind=exports.DATA,
            source="contracts",
            file_format=format,
            content=body,
            row_count=len(rows),
            filters=_filter_values(request.query_params),
        )
    except exports.CodeTaken as exc:
        flash(request, str(exc), "error")
        return _back(request, "/contracts")

    exports.record_lines(
        session,
        export_code=record.code,
        source_kind=exports.CONTRACT,
        source_ids=[c.id for c in rows],
    )
    for contract in rows:
        contract.export_code = record.code
        contract.export_file_name = record.file_name

    session.commit()
    return _download(body, fmt=format, file_name=record.file_name)


def _periods_query(raw, amount_field: str):
    """amount_field 由呼叫端給，不在這裡從 raw 撈。

    POST /periods/export 的金額欄來自表單，查詢字串裡那個只是畫面帶過來的
    副本 —— 在這裡自己讀 raw 的話，兩邊不一致時會變成「用 A 欄篩掉已匯出、
    卻匯出 B 欄的錢」，而篩掉的那些列正是最不該漏發的。
    """
    values, errors = parse_values(PERIOD_FILTERS, raw)
    stmt = (
        select(BonusPeriod)
        .join(Contract, BonusPeriod.contract_id == Contract.id)
        # 一次把合約撈進來：期間發放本身只有金額，看不出是誰的
        .options(joinedload(BonusPeriod.contract))
    )
    stmt = apply_filters(stmt, PERIOD_FILTERS, values, (BonusPeriod, Contract))
    stmt = _apply_exported(
        stmt, values, BonusPeriod.id,
        source_kind=exports.PERIOD, amount_field=amount_field,
    )
    return stmt.order_by(BonusPeriod.period_start.desc(), Contract.trade_date.desc()), errors


@router.get("/periods")
async def list_periods(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("data.view"))]):
    stmt, errors = _periods_query(
        request.query_params, _chosen_amount_field(request.query_params)
    )
    rows = session.scalars(stmt.limit(LIST_LIMIT)).all()
    context = {
        "rows": rows, "fields": PERIOD_FILTERS, "errors": errors,
        # 預設值先填進 values，模板才選得到 —— macro 是 {% from %} 匯入的，
        # 看不到頁面的 context，傳 default_amount_field 進去永遠是 Undefined
        "values": {
            **dict(request.query_params),
            "amount_field": request.query_params.get("amount_field")
                            or crm.DEFAULT_AMOUNT_FIELD,
        },
        "options": {
            "period_start": session.scalars(
                select(BonusPeriod.period_start).distinct()
                .order_by(BonusPeriod.period_start.desc())
            ).all(),
            "bonus_day": _bonus_day_options(session),
        },
        "limit": LIST_LIMIT, "truncated": len(rows) == LIST_LIMIT,
        "export_path": "/periods/export", "user": user,
        # 「出過沒」是針對目前選的金額欄問的，換一個金額欄答案就不一樣
        "exported_map": exports.exported_lookup(
            session, source_kind=exports.PERIOD, source_ids=[r.id for r in rows],
            amount_field=_chosen_amount_field(request.query_params),
        ),
        "amount_fields": list(crm.AMOUNT_FIELDS.items()),
        "default_amount_field": crm.DEFAULT_AMOUNT_FIELD,
    }
    return render(
        request,
        _table_template(request, "data/periods.html", "data/_periods_table.html"),
        context,
    )


def _report_problems(request: Request, problems: list) -> None:
    """把有錯的列顯示出來。有任何一列有錯就不匯出（需求第 6 節）。

    一列一則訊息、最多十則：錯誤通常是同一個原因重複幾百次，十則就看得出來
    是什麼問題，全部印出來只會把畫面洗掉。
    """
    shown = problems[:10]
    for index, movement, reasons in shown:
        account = movement.account_number or "（帳號空白）"
        flash(request, f"第 {index} 列 {account}：{'；'.join(reasons)}", "error")
    if len(problems) > len(shown):
        flash(request, f"另有 {len(problems) - len(shown)} 列有同類問題，未全部列出。", "error")


def _prepare(request: Request, session, *, format: str, amount_field: str):
    """查資料、組出 CRM 列、驗證。預覽與實際下載共用同一份，不會對不起來。

    純讀取，不寫任何東西 —— 寫 export_record 與蓋章只發生在使用者按下確認
    之後。按了匯出又在存檔視窗按取消是最容易發生的事，而瀏覽器不會告訴我們，
    所以那一刻不能留下「已匯出」的痕跡。
    """
    if format not in _MEDIA_TYPES:
        flash(request, f"不支援的匯出格式「{format}」。", "error")
        raise _Rejected
    if amount_field not in crm.AMOUNT_FIELDS:
        flash(request, f"不支援的金額欄位「{amount_field}」。", "error")
        raise _Rejected

    stmt, _ = _periods_query(request.query_params, amount_field)
    rows = session.scalars(stmt.limit(EXPORT_LIMIT)).all()

    # 金額是空的或 0 就不是一筆出入金，不該產生一列 amount=0 再讓驗證去擋它。
    # 來源列要留著：匯出成功後要回頭在每一列蓋上「出現在哪一份檔」。
    exported = [row for row in rows if getattr(row, amount_field)]
    movements = [
        crm.from_amount(
            amount_micros=getattr(row, amount_field),
            account_number=row.contract.buy_account,
            period_start=row.period_start,
            period_end=row.period_end,
            field=amount_field,
        )
        for row in exported
    ]

    if not movements:
        label = crm.AMOUNT_FIELDS[amount_field]
        flash(request, f"目前的篩選條件下，「{label}」沒有任何金額可以匯出。", "error")
        raise _Rejected

    # 超過上限就是被截斷了。不講的話操作者會以為檔裡就是全部，而剩下的列
    # 既沒進檔也沒蓋章
    return exported, movements, crm.validate_all(movements), len(rows) == EXPORT_LIMIT


@router.get("/periods/export")
async def preview_export(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("export.preview"))],
    format: str = "xlsx",
    amount_field: str = crm.DEFAULT_AMOUNT_FIELD,
):
    """確認頁：看過筆數、總額與重複提醒之後，才真的產檔。"""
    amount_field = amount_field or crm.DEFAULT_AMOUNT_FIELD
    try:
        exported, movements, problems, truncated = _prepare(
            request, session, format=format, amount_field=amount_field
        )
    except _Rejected:
        return _back(request, "/periods")

    # 先前已經出過的列（同一個金額欄）。擋不住重複上傳 CRM，但按下確認之前
    # 至少看得到
    seen = exports.exported_lookup(
        session, source_kind=exports.PERIOD,
        source_ids=[row.id for row in exported], amount_field=amount_field,
    )
    already = [(row, seen[row.id]) for row in exported if row.id in seen]
    label = crm.AMOUNT_FIELDS[amount_field]
    return render(
        request,
        "data/export_preview.html",
        {
            "user": user,
            "subtitle": f"{label} · {format}",
            "back_url": _query_url(request, "/periods"),
            "back_label": "週表",
            "action_url": _query_url(request, "/periods/export"),
            "exclude_url": _with(request, "/periods/export", exported="no"),
            # 確認頁看到的筆數與淨額一起送回去。按下確認前若有人匯入了新資料，
            # 產出的檔就不是操作者核對過的那一批 —— 而這是要上傳 CRM 的錢
            "form_fields": [
                ("format", format), ("amount_field", amount_field),
                ("expected_rows", len(movements)), ("expected_net", _net_micros(movements)),
            ],
            "summary": [
                ("內容", "CRM 批次出入金（七欄）"
                          + ("，CSV 可上傳 CRM" if format == "csv"
                             else "，xlsx 是給人核對用的，不能上傳")),
                ("金額欄", label),
                ("筆數", len(movements)),
                ("淨額", f"US$ {format_usd(_net_micros(movements))}"),
                ("格式", f"{format}（UTF-8 不帶 BOM）" if format == "csv" else format),
            ],
            "columns": crm.CSV_COLUMNS,
            "preview_rows": [m.as_row() for m in movements[:20]],
            "row_count": len(movements),
            "problems": problems[:20],
            "problem_count": len(problems),
            "already": [
                (f"{row.contract.buy_account}　{row.period_start} ～ {row.period_end}",
                 code, file_name)
                for row, (code, file_name) in already[:20]
            ],
            "already_count": len(already),
            "truncated": truncated,
            "export_limit": EXPORT_LIMIT,
            "already_warning": "這些錢已經出現在下面那些匯出裡。如果那些檔已經上傳 CRM，"
                               "再上傳一次就會重複入帳 —— CRM 不會擋，系統目前也擋不住，"
                               "只能在這裡提醒你。",
        },
    )


@router.post("/periods/export")
async def export_periods(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("export.run"))],
    format: Annotated[str, Form()] = "xlsx",
    amount_field: Annotated[str, Form()] = crm.DEFAULT_AMOUNT_FIELD,
    expected_rows: Annotated[int | None, Form()] = None,
    expected_net: Annotated[int | None, Form()] = None,
):
    """真的產檔：登記匯出紀錄、在來源列蓋章、把檔案送出去。"""
    amount_field = amount_field or crm.DEFAULT_AMOUNT_FIELD
    try:
        exported, movements, problems, truncated = _prepare(
            request, session, format=format, amount_field=amount_field
        )
    except _Rejected:
        return _back(request, "/periods")

    if _changed_since_preview(
        request, expected_rows, len(movements), expected_net, _net_micros(movements)
    ):
        return RedirectResponse(_query_url(request, "/periods/export"), status_code=303)

    if problems:
        flash(request, f"有 {len(problems)} 列不符合 CRM 的欄位規則，已取消匯出。", "error")
        _report_problems(request, problems)
        return _back(request, "/periods")

    body = crm.to_csv(movements) if format == "csv" else crm.to_xlsx(movements)
    try:
        record = exports.record_export(
            session,
            actor=user.username,
            kind=exports.CRM,
            source="periods",
            file_format=format,
            content=body,
            row_count=len(movements),
            amount_field=amount_field,
            total_micros=_net_micros(movements),
            filters=_filter_values(request.query_params),
        )
    except exports.CodeTaken as exc:
        flash(request, str(exc), "error")
        return _back(request, "/periods")

    # 逐列綁定來源資料（需求第 6 節第 2 點）。「這筆出過沒」問的是 export_line，
    # 而且帶著金額欄 —— 小計與 MT 扣帳是兩筆不同的錢，各自獨立。
    # 與產檔在同一個交易裡 —— 檔送出去了卻沒記到，下次就會再送一次同樣的錢。
    exports.record_lines(
        session,
        export_code=record.code,
        source_kind=exports.PERIOD,
        source_ids=[row.id for row in exported],
        amount_field=amount_field,
    )
    # 來源列上再留一份「最近一次」，列表頁與對帳時一眼看得到
    for row in exported:
        row.export_code = record.code
        row.export_file_name = record.file_name

    session.commit()
    return _download(body, fmt=format, file_name=record.file_name)
