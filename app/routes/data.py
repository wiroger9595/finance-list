"""已匯入資料的檢視頁：合約（總表）與期間發放（週表）。

跟 /imports 的預覽頁是兩回事 —— 那邊看的是「還沒確認的某一批」，這裡看的是
「已經收進來的全部資料」，跨批次。

篩選條件由 CONTRACT_FILTERS / WEEKLY_FILTERS 這兩份欄位定義產生 —— 加一個
欄位就多一個控制項，模板不用動。條件的比對只在後端做一次：前端的即時篩選是
把條件送回來重畫表格，不是自己再寫一套比對。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.orm import joinedload

from app import crm, exports, table_columns, weekly, weekly_reports
from app import periods as period_rules
from app.audit import record_action
from app.auth import DbSession, require_perm
from app.exporting import Section, sections_to_csv, sections_to_xlsx, to_csv, to_xlsx
from app.money import format_usd
from app.models import Contract, User, WeeklyPayout, utcnow
from app.table_filters import FilterField, apply_filters, filter_rows, parse_values
from app.web import flash, render

router = APIRouter()

# 每頁畫幾列。固定這四個值，不收網址上的任意數字 —— per_page=100000 等於把
# 分頁繞過去，整張表又會一次畫出來。預設取最小的，第一次開頁面最輕。
PAGE_SIZES = (30, 50, 70, 100)
DEFAULT_PAGE_SIZE = PAGE_SIZES[0]
# 匯出不受畫面分頁限制 —— 匯出的目的就是把全部帶走
EXPORT_LIMIT = 50_000

# 總表的欄位（畫面與匯出各印哪幾欄）定義在 app/table_columns.py，不在這裡 ——
# 原本畫面一份、匯出一份，兩份各改各的，遲早會出現「畫面看得到、匯出沒有」。
# 哪幾欄要印是全站共用的設定，由 /settings/columns 決定。


# 匯出狀態。兩頁都有，但各自解析到自己那張表的 export_file_name ——
# 週表的 models 是 (WeeklyPayout, Contract)，先找到的是 WeeklyPayout 的那一欄。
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
    FilterField("bonus_day_of_month", "紅利日", "select", ("bonus_day_of_month",)),
    FilterField("bonus_status", "狀態", "select", ("bonus_status",)),
]

# 客戶只加在合約頁，不進 _SHARED_FILTERS —— 週表那邊已經有「帳號或姓名」，
# 再多一個 105 項的下拉只是把篩選列擠爆。
#
# 比對客戶編號不比對姓名：兩位同名客戶用姓名篩會互相撈到對方的合約。
# 客戶名單頁點某位客戶就是靠這個條件跳過來的，數字要對得起來。
CONTRACT_FILTERS = _SHARED_FILTERS + [
    FilterField("client_code", "客戶", "select", ("client_code",)),
    EXPORTED_FILTER,
]

# 系統從總表算出來的那張表。這裡沒有「發放日」這個欄位 —— 發放日的區間就是
# 期間本身（period/period_end，由 filter_bar 直接畫出來），兩個都放就是兩個
# 控制項搶同一件事（使用者決定，2026-12-29）。
# 選「尚未匯出」之後再匯出，出過的那些就自動不會再出現在檔裡
WEEKLY_FILTERS = _SHARED_FILTERS + [
    FilterField("bonus", "紅利(NT$)", "money_range", ("bonus",)),
    FilterField("subtotal", "小計(NT$)", "money_range", ("subtotal",)),
    FilterField("mt_debit", "MT扣帳(US$)", "money_range", ("mt_debit",)),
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

    format 與 amount_field 在 detail 裡單獨記了，page / per_page 是看到第幾頁
    —— 匯出不分頁，記下來只會讓人以為那一批只匯了一頁。
    """
    # show 要留：它決定檔裡出哪一區，是這批錢的範圍，不只是畫面的事
    skip = ("format", "partial", "amount_field", "page", "per_page")
    return {key: value for key, value in raw.items() if key not in skip}


def _bonus_day_options(session) -> dict[str, list]:
    """篩選列上那幾個下拉的選項，一律是 (值, 顯示文字)。

    成對而不是單純的值清單：客戶下拉送出的是 client.id，但畫面上要寫姓名，
    兩者不同。其餘兩個下拉值與顯示一樣，照樣成對 —— 模板只處理一種形狀。

    號數是整數欄，order_by 就是數字序 —— 不會再有「每月 2 號」排在「每月 14 號」
    後面的問題。兩個下拉都濾掉 null：那代表「這一列是另一種」，不是一個可選值。
    """
    days = session.scalars(
        select(Contract.bonus_day_of_month).distinct()
        .where(Contract.bonus_day_of_month.is_not(None))
        .order_by(Contract.bonus_day_of_month)
    ).all()
    statuses = session.scalars(
        select(Contract.bonus_status).distinct()
        .where(Contract.bonus_status.is_not(None))
        .order_by(Contract.bonus_status)
    ).all()
    # 客戶下拉只有合約頁用得到（CONTRACT_FILTERS），週表那份定義裡沒有這一欄，
    # 多撈一份也不會被畫出來。
    #
    # 值是客戶編號 —— 篩選條件比對的是 contract.client_code，送姓名進來會
    # 一筆都篩不到。選項直接跟客戶主檔拿，同名的人它會補上編號。
    from app.clients import options as client_options

    # 「帳號或姓名」那一格可以挑的現有值。打字猜不到的值篩不出東西，而畫面
    # 只會變成空的一片 —— 挑得到的每一個一定篩得出列。
    #
    # 值取自 contract 而不是 client：這個條件比對的是 contract.buy_account 與
    # contract.client_name（檔案原文），拿客戶主檔的姓名來挑，遇到改過名的
    # 客戶會挑到一個篩不到任何列的字。
    accounts = session.scalars(
        select(Contract.buy_account).distinct().order_by(Contract.buy_account)
    ).all()
    names = session.scalars(
        select(Contract.client_name).distinct()
        .where(Contract.client_name.is_not(None))
        .order_by(Contract.client_name)
    ).all()

    return {
        "bonus_day_of_month": [(d, d) for d in days],
        "bonus_status": [(s, s) for s in statuses],
        "client_code": client_options(session),
        "q": [(v, v) for v in [*names, *accounts]],
    }


def _as_date(raw: str | None) -> date | None:
    """讀不出來回 None（不是錯誤）—— 網址被手改過不該整頁壞掉。"""
    try:
        return date.fromisoformat(raw) if raw else None
    except ValueError:
        return None


def _table_template(request: Request, full: str, partial: str) -> str:
    """即時篩選只要表格那一塊，整頁重畫會讓游標跳掉。"""
    return partial if "partial" in request.query_params else full


def _chosen_paging(raw) -> tuple[int, int]:
    """網址上的 page 與 per_page，正規化成能用的值。

    認不得的一律回預設而不是報錯：這兩個參數是畫面自己的事，網址被改壞時該
    退回第一頁，不該整頁壞掉。per_page 只收 PAGE_SIZES 裡的值 —— 放行任意
    數字就等於留了一個把分頁繞過去的後門。
    """
    try:
        per_page = int(raw.get("per_page") or 0)
    except ValueError:
        per_page = 0
    try:
        page = int(raw.get("page") or 1)
    except ValueError:
        page = 1
    return max(page, 1), per_page if per_page in PAGE_SIZES else DEFAULT_PAGE_SIZE


def _page_url(request: Request, page: int) -> str:
    """換頁連結。後端算好，filters.js 還沒載入也換得了頁。

    partial 不帶進去：這是給人按的連結，按了要拿到整頁，不是一塊表格片段。
    """
    params = {key: value for key, value in request.query_params.items()
              if key not in ("page", "partial")}
    params["page"] = page
    return f"{request.url.path}?{urlencode(params)}"


def _paging(request: Request, total: int) -> dict:
    """分頁列要畫的東西，外加這一頁要從第幾列開始撈。

    頁碼超出範圍時夾回最後一頁 —— 停在超出去的那一頁只會看到空白，而看的人
    分不出是自己把網址改壞了還是資料真的沒了。
    """
    page, per_page = _chosen_paging(request.query_params)
    pages = max(1, -(-total // per_page))
    page = min(page, pages)
    return {
        "page": page, "pages": pages, "total": total,
        "per_page": per_page, "page_sizes": PAGE_SIZES,
        "offset": (page - 1) * per_page,
        "prev_url": _page_url(request, page - 1) if page > 1 else None,
        "next_url": _page_url(request, page + 1) if page < pages else None,
    }


def _total_rows(session, stmt) -> int:
    """符合條件的總列數。

    order_by 先拿掉：排序對 count 沒有意義，而帶著排序進子查詢有些資料庫會
    直接拒絕。
    """
    return session.scalar(
        select(func.count()).select_from(stmt.order_by(None).subquery())
    ) or 0


def _chosen_period(session, raw) -> tuple[date, date]:
    """要看哪一段期間的（起日, 迄日）。

    起訖兩個都由網址帶，兩個都照填的用 —— 預設的一期是週六～週五，但補算、
    對帳時會想看跨兩週或只看三天，固定成七天就只能回去改網址。
    只填起日就自動補成七天；**兩個都沒填時一律是本期**（今天所在的週六～週五）。

    一度改成「最近產生過的那一期」，但那個預設不會跟著日曆走 —— 下禮拜打開
    還是停在上次產生的期間，看的人會以為那就是最新的一期。沒快照就顯示試算，
    按「產生週表…」才定案，所以停在本期不會看到空白。
    （使用者決定，2026-12-29）
    """
    start = _as_date(raw.get("period"))
    if start is None:
        return period_rules.week_period(utcnow())

    end = _as_date(raw.get("period_end"))
    # 迄日早於起日等於沒填 —— 擋住會讓人卡在改日期的中途改不動
    if end is not None and end >= start:
        return start, end
    # 只給起日時，產生過的那一期用它自己的迄日（可能不是七天），其餘補成一期
    existing = weekly_reports.latest(session, start)
    return start, existing.period_end if existing else start + timedelta(days=6)


@dataclass(frozen=True)
class _Estimate:
    """從總表現算出來的一列，還沒存成快照。

    欄位名刻意跟 WeeklyPayout 一模一樣 —— 模板、篩選、合計都不必分辨自己手上
    拿到的是哪一種列。

    id 是 None：試算的列從來沒被匯出過，所以 exported_map.get(None) 回「尚未
    匯出」正好是對的答案，不是碰巧。
    """

    id: None
    contract: Contract
    section: str
    payout_date: date
    # 這一列屬於哪一期。CRM 的 note 欄會用到，而且快照上本來就有這兩欄 ——
    # 少了它們，試算的列在下游會長得跟快照的列不一樣
    period_start: date
    period_end: date
    bonus: int | None
    bonus_3pct: int | None
    bonus_3pct_third: int | None
    entry_cost: int | None
    subtotal: int | None
    mt_debit: int | None
    used_fx_rate: str | None
    used_rate_coefficient: str | None
    report_id: None = None


def _estimate_rows(session, period_start: date, period_end: date) -> list[_Estimate]:
    """這一段還沒產生快照時，直接從 contract 算出來給人看。

    走的是 /periods/generate 預覽用的同一支產生器（weekly.generate），所以
    畫面上看到的就是按下「產生週表…」會寫進去的那些數字。

    **不寫任何東西。** 要定案得走 /periods/generate 的 POST —— 這裡自動存檔
    的話，光是開個頁面就會產生一份快照，而快照是「已發放的錢」的憑據。
    """
    report = weekly.generate(
        weekly_reports.source_rows(session),
        period_start=period_start,
        period_end=period_end,
    )
    if not report.lines:
        return []
    contracts = {
        c.id: c
        for c in session.scalars(
            select(Contract).where(Contract.id.in_({line.key for line in report.lines}))
        )
    }
    # 排序跟 _weekly_query 的 order_by 對齊 —— 同一個畫面換個狀態就重排，
    # 看的人會以為資料變了。兩段 sort 靠 Python 的穩定排序疊出
    # (區塊, 發放日, 進場日 desc)
    report.lines.sort(key=lambda line: contracts[line.key].trade_date
                      if line.key in contracts else date.min, reverse=True)
    report.lines.sort(key=lambda line: (line.section == weekly.PERF3, line.payout_date))
    return [
        _Estimate(
            id=None,
            contract=contracts[line.key],
            period_start=period_start,
            period_end=period_end,
            section=line.section,
            payout_date=line.payout_date,
            bonus=line.bonus,
            bonus_3pct=line.bonus_3pct,
            bonus_3pct_third=line.bonus_3pct_third,
            entry_cost=line.entry_cost,
            subtotal=line.subtotal,
            mt_debit=line.mt_debit,
            used_fx_rate=line.used_fx_rate,
            used_rate_coefficient=line.used_rate_coefficient,
        )
        for line in report.lines
        if line.key in contracts
    ]


def _weekly_query(raw, period_start: date, period_end: date, amount_field: str):
    """發放日落在起訖之間的快照列，加上篩選列的條件。

    按發放日而不是按快照的 period_start 篩：篩選列第一個那組日期問的是「這段
    期間要發哪些錢」，而一段期間可能橫跨好幾份快照（補算舊的那幾期就是這樣）。
    照 period_start 比對的話，選 12/01～12/31 會因為沒有一份快照剛好從 12/01
    開始而整張表空白 —— 日期選得到卻篩不出東西，比選不到更難理解。

    列表、匯出與即時篩選共用同一份條件，不會有「畫面跟匯出對不起來」。
    """
    values, errors = parse_values(WEEKLY_FILTERS, raw)
    stmt = (
        select(WeeklyPayout)
        .join(Contract, WeeklyPayout.contract_id == Contract.id)
        # 一次把合約撈進來：快照上只有金額，看不出是誰的
        .options(joinedload(WeeklyPayout.contract))
        # 一律按發放日切，業績列也一樣 —— 它那個日期是「進場滿 7 天」那一天，
        # 本來就落在本期內。這裡一度為業績列開過特例（當時它放的是入金日），
        # 連同那個決定一起收回了，見 weekly._perf3_line。
        .where(WeeklyPayout.payout_date.between(period_start, period_end))
    )
    stmt = apply_filters(stmt, WEEKLY_FILTERS, values, (WeeklyPayout, Contract))
    stmt = _apply_exported(
        stmt, values, WeeklyPayout.id,
        source_kind=exports.WEEKLY, amount_field=amount_field,
    )
    # 紅利區在上、業績3% 區在下，照 Eda 的週報表排（她那張表就是兩區，各有
    # 各的小計）。不分區的話業績列會依日期浮到最前面 —— 它的日期是入金日、
    # 落在本期之前，夾在紅利列中間看起來就像跑錯地方。
    order = stmt.order_by(
        case((WeeklyPayout.section == weekly.PERF3, 1), else_=0),
        WeeklyPayout.payout_date,
        Contract.trade_date.desc(),
    )
    return order, errors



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
    # 哪幾欄要印是全站共用的設定（/settings/columns）。表頭、格子與合計列都
    # 跑這一份，關掉一欄三個地方一起少，不會錯位
    contract_hidden = table_columns.hidden_for(session, table_columns.CONTRACT)
    contract_columns = table_columns.screen_columns(table_columns.CONTRACT, contract_hidden)
    # 先數再撈：頁碼要夾回範圍內，得先知道總共幾頁
    paging = _paging(request, _total_rows(session, stmt))
    rows = session.scalars(
        stmt.offset(paging["offset"]).limit(paging["per_page"])
    ).all()
    context = {
        "rows": rows, "fields": CONTRACT_FILTERS, "errors": errors,
        "values": dict(request.query_params),
        "options": _bonus_day_options(session),
        "columns": contract_columns,
        "totals": _totals(
            session, stmt,
            table_columns.total_fields(table_columns.CONTRACT, contract_hidden),
        ),
        **paging,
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


def _contract_rows(rows, *, exported: dict[int, tuple[str, str]]) -> list[dict]:
    """匯出要用的列。

    exported 是 exported_lookup 的結果（{列 id: (匯出編號, 檔名)}），分組的旗標
    與檔案裡那兩欄都從它推出來 —— 一個真相來源，不會有「標了 exported 卻查不到
    是哪一份」這種自相矛盾。作廢的匯出它本來就排除掉了，所以作廢之後兩邊會一起
    變回「沒出過」。

    沒有預設值是刻意的：漏傳的話整份檔會標成「沒出過」，而那正是操作者拿來判斷
    「這些是新的錢」的依據 —— 錯得安靜，又剛好錯在要緊的方向。
    """
    return [
        {
            # 不是一個欄位定義，所以不會印成格子；exporting 拿它分工作表
            "exported": c.id in exported,
            "export_code": exported.get(c.id, (None, None))[0],
            "export_file_name": exported.get(c.id, (None, None))[1],
            "trade_date": c.trade_date, "buy_account": c.buy_account,
            "sell_account": c.sell_account, "client_name": c.client_name,
            "amount_usd": c.amount_usd,
            # 原文與人工指定的金額：少了它們，匯出檔上那一列會是一格空白，
            # 對帳的人看不出是漏填還是非美元
            "amount_raw": c.amount_raw,
            "override_amount_usd": c.override_amount_usd,
            "bonus_day_of_month": c.bonus_day_of_month, "bonus_status": c.bonus_status,
            "fx_rate": c.fx_rate, "rate_coefficient": c.rate_coefficient,
            "bonus_days": c.bonus_days,
            "bonus": c.bonus, "bonus_3pct": c.bonus_3pct,
            "bonus_3pct_third": c.bonus_3pct_third, "entry_cost": c.entry_cost,
            "subtotal": c.subtotal, "amount_twd": c.amount_twd,
            "receipt_note": c.receipt_note, "doc_no": c.doc_no, "remark": c.remark,
            "override_fx_rate": c.override_fx_rate,
            "override_rate_coefficient": c.override_rate_coefficient,
            "override_reason": c.override_reason,
        }
        for c in rows
    ]


def _totals(session, stmt, fields: list[str]) -> dict[str, int | None]:
    """整個篩選結果的各欄合計，用一次聚合查出來。

    **不是這一頁的合計**：把畫面上這一頁加一加當成總數，對帳的人會拿它去比
    Eda 的合計，然後以為系統少算了錢 —— 少掉的其實在第二頁。

    一欄都沒有值時 SUM 回 None，照樣往外傳：畫面印「—」而不是 0，0 看起來
    像真的算出來是零。
    """
    if not fields:
        return {}
    sub = stmt.order_by(None).subquery()

    def total(f: str):
        # 金額的人工指定要算進來，與 stats.inflow_usd、clients.contract_stats
        # 同一條規則。週表那張表沒有這兩欄，所以看 sub 有沒有再決定
        if f == "amount_usd" and "override_amount_usd" in sub.c:
            return func.sum(func.coalesce(sub.c.override_amount_usd, sub.c[f]))
        return func.sum(sub.c[f])

    row = session.execute(select(*[total(f) for f in fields])).one()
    return dict(zip(fields, row))


def _contract_export_columns(session) -> list[tuple[str, str]]:
    """這次要出哪幾欄。與畫面同一份設定 —— 畫面藏起來的欄位不會留在檔案裡。"""
    return table_columns.export_columns(
        table_columns.CONTRACT, table_columns.hidden_for(session, table_columns.CONTRACT)
    )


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
    export_cols = _contract_export_columns(session)
    money_fields = table_columns.export_money_fields(table_columns.CONTRACT)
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
            # 這次的檔會有哪幾欄 —— 欄位開關關掉一欄，檔案裡就少一欄，而
            # 少一欄在 CSV 上看不出來，按下確認之前看得出來
            "columns": [label for _, label in export_cols],
            # 金額要格式化才看得懂：DB 存的是 micros，直接印會是 100000000000。
            # 確認頁的用途就是讓人核對金額，這一欄印錯等於整個關卡失效
            "preview_rows": [
                [_display_cell(row.get(key), key, money_fields) for key, _ in export_cols]
                for row in _contract_rows(rows[:20], exported=seen)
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

    # 這次之前出過的那些。查詢必須在 record_lines 之前 —— 跑在後面的話這一批
    # 剛被登記進去，整份檔就會標成 exported
    seen = exports.exported_lookup(
        session, source_kind=exports.CONTRACT, source_ids=[c.id for c in rows]
    )
    payload = _contract_rows(rows, exported=seen)
    export_cols = _contract_export_columns(session)
    money_fields = table_columns.export_money_fields(table_columns.CONTRACT)
    body = (
        to_xlsx(payload, export_cols, money_fields)
        if format == "xlsx"
        else to_csv(payload, export_cols, money_fields)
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


# 畫面上顯示哪一區，空字串＝兩區都顯示。
#
# **只管畫面，不進匯出**：匯出的是要上傳 CRM 的一批錢，看畫面時順手選了
# 「只看紅利」就少匯掉業績那一半的話，沒有人會在 CSV 上發現。（使用者決定，2026-12-30）
SECTION_VIEWS = (("", "全部"), (weekly.BONUS, "紅利"), (weekly.PERF3, "業績 3%"))
SECTION_NAMES = dict(SECTION_VIEWS)


def _chosen_section(raw) -> str:
    """網址上的 show。不認得的值一律當「全部」，不要空白一片。"""
    chosen = raw.get("show") or ""
    return chosen if any(chosen == key for key, _ in SECTION_VIEWS) else ""


@dataclass(frozen=True)
class _Summary:
    """整段期間的概況：各區幾列、各區合計、出自哪幾份快照。

    分頁之後最容易算錯的就是合計。把畫面上這一頁加一加當成「這一期要發多少
    錢」，對帳的人會拿它去比 Eda 的合計，然後以為系統少算了錢 —— 而少掉的其實
    在第二頁。所以合計一律另外問一次全部符合條件的列，跟頁碼無關。

    快照清單同理：表頭寫的是「這一段的數字出自哪幾份快照」，只收這一頁的
    report_id 的話，跨兩份快照的期間在第一頁會少講一份。
    """

    bonus_rows: int
    perf3_rows: int
    bonus: int
    perf3: int
    report_ids: set

    @property
    def rows(self) -> int:
        return self.bonus_rows + self.perf3_rows


def _weekly_summary(session, stmt) -> _Summary:
    """整段的合計，用一次聚合查出來 —— 不把幾百列撈進記憶體只為了加總。"""
    sub = stmt.order_by(None).subquery()
    counted = {
        section: (count, total)
        for section, count, total in session.execute(
            select(sub.c.section, func.count(),
                   func.coalesce(func.sum(sub.c.subtotal), 0))
            .group_by(sub.c.section)
        )
    }
    bonus_rows, bonus = counted.get(weekly.BONUS, (0, 0))
    perf3_rows, perf3 = counted.get(weekly.PERF3, (0, 0))
    return _Summary(
        bonus_rows=bonus_rows, perf3_rows=perf3_rows, bonus=bonus, perf3=perf3,
        report_ids=set(session.scalars(select(sub.c.report_id).distinct())),
    )


def _rows_summary(rows) -> _Summary:
    """試算那條路的合計 —— 列本來就都在記憶體裡，直接加。"""
    bonus_rows = [r for r in rows if r.section == weekly.BONUS]
    perf3_rows = [r for r in rows if r.section == weekly.PERF3]
    return _Summary(
        bonus_rows=len(bonus_rows), perf3_rows=len(perf3_rows),
        bonus=sum(r.subtotal or 0 for r in bonus_rows),
        perf3=sum(r.subtotal or 0 for r in perf3_rows),
        # 試算的列還沒有快照，report_id 一律是 None
        report_ids=set(),
    )


def _sections(rows, shown: str, summary: _Summary) -> dict:
    """拆成紅利區與業績3% 區：各自的列、各自的合計，以及兩者的總計。

    分開加而不是只給一個總數：Eda 的週表上是三格（紅利合計、業績3%合計、
    紅利+業績總計），畫面只印一個數字的話，對帳的人會拿它去比她的「紅利合計」，
    然後以為系統多算了錢 —— 多出來的其實是業績區，她自己的總計也含著它。

    列也在這裡分好而不是丟給模板用 selectattr 篩：section 的值是 weekly 定義的
    常數，模板寫死 'bonus' 字串的話，改常數不會有人發現。shown 要比對同一組
    常數，所以「這一區印不印」的布林也在這裡算完才給模板。

    **合計與列數來自 summary，不是 rows**：rows 只有這一頁。
    """
    return {
        "weekly_bonus_rows": [r for r in rows if r.section == weekly.BONUS],
        "weekly_perf3_rows": [r for r in rows if r.section == weekly.PERF3],
        "weekly_bonus_count": summary.bonus_rows,
        "weekly_perf3_count": summary.perf3_rows,
        "weekly_bonus_subtotal": summary.bonus,
        "weekly_perf3_subtotal": summary.perf3,
        "weekly_subtotal": summary.bonus + summary.perf3,
        "weekly_total_rows": summary.rows,
        "show_bonus": shown in ("", weekly.BONUS),
        "show_perf3": shown in ("", weekly.PERF3),
        # 畫面上實際印幾列。用 rows 本身而不是兩區相加：相加會把 section 不是
        # 這兩個常數的列靜靜吃掉，底下的列數就跟表格對不起來
        "weekly_shown_rows": len(rows),
    }


def _weekly_columns(session) -> dict:
    """兩區各自要印哪幾欄，以及各自的合計要加哪幾欄。

    一次問兩張表，分開問會是兩趟。
    """
    hidden = table_columns.hidden_map(
        session, (table_columns.WEEKLY_BONUS, table_columns.WEEKLY_PERF3)
    )
    return {
        "bonus_columns": table_columns.screen_columns(
            table_columns.WEEKLY_BONUS, hidden[table_columns.WEEKLY_BONUS]
        ),
        "perf3_columns": table_columns.screen_columns(
            table_columns.WEEKLY_PERF3, hidden[table_columns.WEEKLY_PERF3]
        ),
        "bonus_total_fields": table_columns.total_fields(
            table_columns.WEEKLY_BONUS, hidden[table_columns.WEEKLY_BONUS]
        ),
        "perf3_total_fields": table_columns.total_fields(
            table_columns.WEEKLY_PERF3, hidden[table_columns.WEEKLY_PERF3]
        ),
    }


def _section_totals(session, stmt, columns: dict, estimated_rows) -> dict:
    """紅利區與業績區各自的合計，兩區一次問完。

    estimated_rows 不是 None 代表這一段還沒有快照，畫面上是試算的結果 ——
    那些列沒進資料庫，只能在記憶體裡加。
    """
    fields = sorted(set(columns["bonus_total_fields"]) | set(columns["perf3_total_fields"]))
    totals = (_rows_totals(estimated_rows, fields) if estimated_rows is not None
              else _weekly_totals(session, stmt, fields))
    return {
        "bonus_totals": totals.get(weekly.BONUS, {}),
        "perf3_totals": totals.get(weekly.PERF3, {}),
    }


def _weekly_totals(session, stmt, fields: list[str]) -> dict[str, dict]:
    """兩區各欄的合計，用一次聚合查出來 —— 跟頁碼無關，問的是整段。

    與 _weekly_summary 同一個理由：畫面上這一頁加一加不是這一期要發的錢。
    """
    if not fields:
        return {}
    sub = stmt.order_by(None).subquery()
    rows = session.execute(
        select(sub.c.section, *[func.sum(sub.c[f]) for f in fields]).group_by(sub.c.section)
    )
    return {row[0]: dict(zip(fields, row[1:])) for row in rows}


def _rows_totals(rows, fields: list[str]) -> dict[str, dict]:
    """試算那條路的合計 —— 列本來就都在記憶體裡，直接加。

    一欄都沒有值時留 None，不是 0：畫面印「—」，0 看起來像真的算出來是零。
    """
    out: dict[str, dict] = {}
    for row in rows:
        bucket = out.setdefault(row.section, {field: None for field in fields})
        for field in fields:
            value = getattr(row, field, None)
            if value is not None:
                bucket[field] = (bucket[field] or 0) + value
    return out


@router.get("/periods")
async def list_periods(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("data.view"))]):
    """系統從總表算出來的發放，分紅利與業績3% 兩區印。

    兩區都是同一份算出來的東西。（Eda 的週表工作表曾經也匯得進來，那條線
    2026-12-30 拔掉 —— 兩張**來源不同**的表擺在一起，對帳時分得清，但平常
    看的人會不確定「要發的錢」是哪一張，而那個不確定比對帳方便更貴。）
    """
    amount_field = _chosen_amount_field(request.query_params)
    shown = _chosen_section(request.query_params)
    chosen, chosen_end = _chosen_period(session, request.query_params)
    stmt, errors = _weekly_query(request.query_params, chosen, chosen_end, amount_field)
    # 合計問的是整段、兩區都算，所以用還沒套「顯示」的那一份
    summary = _weekly_summary(session, stmt)

    # 「顯示」只管畫面（匯出仍含兩區，見 SECTION_VIEWS），但分頁在 SQL 層切，
    # 它就得一起進條件 —— 撈完一頁才挑一區的話，選「只看紅利」會翻到整頁空白
    page_stmt = stmt.where(WeeklyPayout.section == shown) if shown else stmt

    # 這一段還沒產生過快照 → 直接從 contract 算出來給人看。
    #
    # 不這麼做的話，沒按過「產生週表…」的期間一律是空白 —— 而總表裡明明就
    # 有那些合約。快照要保護的是「已經發出去的錢不跟著總表變動」，不是「還沒
    # 算過的期間不准看」。
    estimated = summary.rows == 0
    if estimated:
        values, _ = parse_values(WEEKLY_FILTERS, request.query_params)
        all_rows = filter_rows(_estimate_rows(session, chosen, chosen_end),
                               WEEKLY_FILTERS, values)
        summary = _rows_summary(all_rows)
        shown_rows = [r for r in all_rows if shown in ("", r.section)]
        paging = _paging(request, len(shown_rows))
        rows = shown_rows[paging["offset"]:paging["offset"] + paging["per_page"]]
    else:
        paging = _paging(request, _total_rows(session, page_stmt))
        rows = session.scalars(
            page_stmt.offset(paging["offset"]).limit(paging["per_page"])
        ).all()

    # 這段期間的列可能來自好幾份快照（補算舊期間時就會）。表頭要講出是哪幾份、
    # 誰產生的，否則看到的數字出處不明
    reports = weekly_reports.by_ids(session, summary.report_ids)
    columns = _weekly_columns(session)
    return render(
        request,
        _table_template(request, "data/periods.html", "data/_weekly_table.html"),
        {
            "user": user,
            "weekly_rows": rows, "fields": WEEKLY_FILTERS, "errors": errors,
            # 預設值先填進 values，模板才選得到 —— macro 是 {% from %} 匯入的，
            # 看不到頁面的 context，傳 default_amount_field 進去永遠是 Undefined
            "values": {
                **dict(request.query_params),
                "amount_field": amount_field,
                # 正規化過的才填回去：網址被亂改時下拉要停在「全部」，跟實際
                # 畫到的東西一致
                "show": shown,
            },
            "options": _bonus_day_options(session),
            **paging,
            "export_path": "/periods/export",
            # 第二個匯出：畫面上這兩張表原樣出成檔案，給人核對用。與上面那個
            # CRM 出入金檔是兩回事，見 /periods/table-export 那一段的對照表
            "table_export_path": "/periods/table-export",
            "amount_fields": list(crm.AMOUNT_FIELDS.items()),
            "section_views": SECTION_VIEWS,
            "default_amount_field": crm.DEFAULT_AMOUNT_FIELD,
            "twd_fields": crm.TWD_FIELDS,
            # 「出過沒」是針對目前選的金額欄問的，換一個金額欄答案就不一樣
            "exported_map": exports.exported_lookup(
                session, source_kind=exports.WEEKLY,
                source_ids=[r.id for r in rows], amount_field=amount_field,
            ),
            # 這些數字是現算的、還沒定案 —— 畫面要標出來，而且不給匯出
            "estimated": estimated,
            "weekly_period": chosen,
            "weekly_period_end": chosen_end,
            "weekly_reports": reports,
            **_sections(rows, shown, summary),
            **columns,
            # 合計與列數一樣問整段，不是這一頁。試算那條路沒有 SQL 可以聚合，
            # 列本來就都在記憶體裡，直接加
            **_section_totals(session, stmt, columns,
                              all_rows if estimated else None),
        },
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


def _today() -> date:
    """今天（台北）。包一層是為了測試換得掉 —— period_rules.today 直接讀時鐘。"""
    return period_rules.today()


def _finalise(session, period_start: date, period_end: date, *, actor: str,
              recompute: bool = False):
    """這一期還沒定案就定案它。已經有快照就原封不動回來。

    匯出與定案合併成一個動作（使用者決定，2026-12-29）—— 原本「先產生、再匯出」
    是兩顆按鈕做一件事。**已有的快照預設絕不覆寫**：那是已經發出去的錢，重算
    會把它洗掉，而錢可能已經上傳 CRM 了。

    recompute=True 才覆寫，而且只來自確認頁上那個要人親手勾的框 —— Eda 寄了
    更正版之後，這一期才有辦法刷新。覆寫是更新同一批 WeeklyPayout（見
    weekly_reports.save），但會留下第二份 WeeklyReport：誰在什麼時候重算的，
    之後對帳要查得到。
    """
    existing = weekly_reports.latest(session, period_start)
    if existing is not None and not recompute:
        return existing
    report = weekly.generate(
        weekly_reports.source_rows(session),
        period_start=period_start, period_end=period_end,
    )
    if not report.lines:
        return None
    collision = weekly_reports.collisions(
        session, period_start=period_start, period_end=period_end
    )
    record = weekly_reports.save(session, report, actor=actor, collision=collision)
    record_action(
        session,
        actor=actor,
        action="weekly.generate",
        object_type="weekly_report",
        object_id=f"{period_start}~{period_end}",
        detail={"rule_version": report.rule_version, "lines": len(report.lines),
                "blocked": len(report.blocked), "via": "export",
                "recomputed": bool(recompute)},
    )
    return record


def _prepare(request: Request, session, *, format: str, amount_field: str,
             finalise: str | None = None, recompute: bool = False):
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

    chosen, chosen_end = _chosen_period(session, request.query_params)
    stmt, _ = _weekly_query(request.query_params, chosen, chosen_end, amount_field)
    rows = session.scalars(stmt.limit(EXPORT_LIMIT)).all()
    if rows and finalise and recompute:
        # 勾了「用最新的總表重算」才會走到這裡：覆寫快照，然後重撈 ——
        # 要匯出的是重算後的數字
        _finalise(session, chosen, chosen_end, actor=finalise, recompute=True)
        session.flush()
        rows = session.scalars(
            _weekly_query(request.query_params, chosen, chosen_end, amount_field)[0]
            .limit(EXPORT_LIMIT)
        ).all()
    if not rows:
        if finalise and _finalise(session, chosen, chosen_end, actor=finalise):
            # 按下確認那一刻才定案，然後重撈 —— 要匯出的是剛寫進去的那份快照
            session.flush()
            rows = session.scalars(
                _weekly_query(request.query_params, chosen, chosen_end, amount_field)[0]
                .limit(EXPORT_LIMIT)
            ).all()
        elif finalise is None:
            # 預覽：這一期還沒定案，拿試算的列給人看。**不寫任何東西** ——
            # 確認頁看到的筆數與金額，就是按下確認之後會定案並匯出的那一批。
            values, _ = parse_values(WEEKLY_FILTERS, request.query_params)
            rows = filter_rows(_estimate_rows(session, chosen, chosen_end),
                               WEEKLY_FILTERS, values)[:EXPORT_LIMIT]

    # 「顯示」選了哪一區，就只出哪一區（使用者決定，2026-12-30 改；在那之前
    # 不論畫面選什麼一律兩區都出）。畫面看得到的才進檔 —— 兩邊不一樣的時候，
    # 沒有人會在 CSV 上發現。
    #
    # 擺在這裡而不是進 _weekly_query：定案與重算那幾條路各自重撈過 rows，
    # 條件寫在查詢裡就得跟著複製三份，漏掉一份就是那條路照樣出兩區。
    shown = _chosen_section(request.query_params)
    if shown:
        rows = [row for row in rows if row.section == shown]

    # 金額是空的或 0 就不是一筆出入金，不該產生一列 amount=0 再讓驗證去擋它。
    # 來源列要留著：匯出成功後要回頭在每一列蓋上「出現在哪一份檔」。
    exported, movements, unconvertible = [], [], []
    for row in rows:
        amount = getattr(row, amount_field)
        if not amount:
            continue
        try:
            # 小計那幾欄的快照值是台幣，CRM 收的是美元（見 crm.TWD_FIELDS）
            usd = crm.to_usd_micros(
                amount, field=amount_field, fx_rate=row.used_fx_rate
            )
        except crm.CannotConvert as exc:
            unconvertible.append((row, str(exc)))
            continue
        exported.append(row)
        movements.append(
            crm.from_amount(
                amount_micros=usd,
                account_number=row.contract.buy_account,
                period_start=row.period_start,
                period_end=row.period_end,
                field=amount_field,
            )
        )

    # 換不回美元的列一律擋整批。少發是看得見的，用錯幣別送出去不是 ——
    # 31 倍的入帳在 CRM 那邊長得跟正常的一樣
    if unconvertible:
        flash(
            request,
            f"有 {len(unconvertible)} 列的匯率換不回美元，已取消匯出。",
            "error",
        )
        for row, why in unconvertible[:10]:
            flash(request, f"{row.contract.buy_account}　{row.payout_date}：{why}", "error")
        raise _Rejected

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
        session, source_kind=exports.WEEKLY,
        source_ids=[row.id for row in exported], amount_field=amount_field,
    )
    already = [(row, seen[row.id]) for row in exported if row.id in seen]
    label = crm.AMOUNT_FIELDS[amount_field]
    # 定案與匯出合併之後，原本產生頁那三個警告要搬來這裡 —— 按下確認就會定案，
    # 而定案不可逆（快照是已發放的錢的憑據）。少掉任何一個，人就是在不知情的
    # 狀況下按下去。已經定案過的期間不會再動快照，那時這三段都不算。
    chosen, chosen_end = _chosen_period(session, request.query_params)
    finalised = weekly_reports.latest(session, chosen) is not None
    report = weekly.generate(
        weekly_reports.source_rows(session),
        period_start=chosen, period_end=chosen_end,
    )
    # 已經定案過的期間：拿現算的結果跟快照比，有差就讓人選要不要重算。
    # 沒有這個出口的話，Eda 寄來更正版之後這一期永遠凍在舊數字。
    changes = weekly_reports.changes(
        session, report,
        exported_ids=weekly_reports.exported_payout_ids(session, chosen),
    ) if finalised else []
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
                # 「顯示」選了一區就只出那一區，而少掉的那一半在 CSV 上看不
                # 出來 —— 按下確認之前必須看得到
                ("區域", SECTION_NAMES[_chosen_section(request.query_params)]
                         + ("（兩區都出）" if not _chosen_section(request.query_params)
                            else "（只出這一區，另一區不在這份檔裡）")),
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
            "finalised": finalised,
            "today": _today(),
            "period_start": chosen,
            "period_end": chosen_end,
            # 還沒定案、而且這一期還沒走完 —— 按下去會把進行中的一期凍起來
            "unfinished": not finalised and _today() <= chosen_end,
            # 還沒定案時才列「擋住不發」—— 已定案的那份快照裡本來就沒有它們
            "blocked": [] if finalised else report.blocked[:20],
            "blocked_count": 0 if finalised else len(report.blocked),
            "changes": changes[:20],
            "changes_count": len(changes),
            "risky_count": sum(1 for c in changes if c.exported),
            "collision": None if finalised else weekly_reports.collisions(
                session, period_start=chosen, period_end=chosen_end
            ),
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
    recompute: Annotated[str | None, Form()] = None,
):
    """真的產檔：定案這一期（還沒定案的話）、登記匯出紀錄、蓋章、送出檔案。

    定案與匯出是同一個動作（使用者決定，2026-12-29）—— 原本拆成「產生週表」
    與「匯出」兩顆按鈕，但那是兩步做一件事。
    """
    amount_field = amount_field or crm.DEFAULT_AMOUNT_FIELD
    try:
        exported, movements, problems, truncated = _prepare(
            request, session, format=format, amount_field=amount_field,
            finalise=user.username, recompute=bool(recompute),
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
        source_kind=exports.WEEKLY,
        source_ids=[row.id for row in exported],
        amount_field=amount_field,
    )
    # 來源列上再留一份「最近一次」，列表頁與對帳時一眼看得到
    for row in exported:
        row.export_code = record.code
        row.export_file_name = record.file_name

    session.commit()
    return _download(body, fmt=format, file_name=record.file_name)


# ── 週表「表格原樣匯出」────────────────────────────────────────────────
#
# 與上面的 /periods/export（CRM 批次出入金）是兩個不同的東西，刻意不共用
# _prepare：
#
#   | | CRM 出入金 | 表格原樣匯出 |
#   | 欄位 | 固定七欄（crm.CSV_COLUMNS） | 跟畫面同一份，吃欄位開關 |
#   | 幣別 | 台幣欄換回美元 | 照畫面原樣，不換 |
#   | 蓋章 | 寫 export_line | **不寫** |
#   | 用途 | 上傳 CRM | 給人核對 |
#
# 不蓋章是關鍵：「對帳」那一欄問的是「這筆錢進過哪一份 CRM 檔」。讓一份給人
# 看的報表去蓋章，真的還沒發出去的錢會在畫面上看起來已經發過，而那個誤會要
# 到下一期對不起來才會被發現。

WEEKLY_SECTION_TABLES = (
    (weekly.BONUS, "紅利", table_columns.WEEKLY_BONUS),
    (weekly.PERF3, "業績 3%", table_columns.WEEKLY_PERF3),
)


def _weekly_table_rows(rows, *, exported: dict[int, tuple[str, str]]) -> list[dict]:
    """表格匯出要用的列。鍵名對得上 table_columns 那兩份 exports。

    金額一律原樣帶出去（micros），換算成元交給 exporting —— 在這裡先除一次的話
    小計會經過 float，跟畫面上的數字差一分錢。**不換匯**：台幣欄就是台幣。

    匯率取 used_fx_rate 而不是 contract.fx_rate：人工指定生效後兩者不同，而
    這一列的錢是照 used_ 那個算出來的。

    exported 與畫面的「對帳」欄同一個來源（export_line，帶金額欄），所以檔案
    裡那兩欄跟畫面上看到的一致。試算的列 id 是 None，查不到正好就是「尚未匯出」。
    """
    return [
        {
            "payout_date": p.payout_date,
            "trade_date": p.contract.trade_date,
            "buy_account": p.contract.buy_account,
            "client_name": p.contract.client_name,
            "amount_usd": p.contract.amount_usd,
            "bonus_day_of_month": p.contract.bonus_day_of_month,
            "used_fx_rate": p.used_fx_rate,
            "used_rate_coefficient": p.used_rate_coefficient,
            "bonus": p.bonus,
            "bonus_3pct": p.bonus_3pct,
            "bonus_3pct_third": p.bonus_3pct_third,
            "entry_cost": p.entry_cost,
            "subtotal": p.subtotal,
            "mt_debit": p.mt_debit,
            "export_code": exported.get(p.id, (None, None))[0],
            "export_file_name": exported.get(p.id, (None, None))[1],
        }
        for p in rows
    ]


def _weekly_table_sections(session, rows, *, amount_field: str):
    """兩區各自一塊：自己的欄位、自己的列。回傳 (sections, 要套金額格式的欄位)。

    空的那一區不進檔：畫面上留一張空表是為了說「這裡篩不到東西」，檔案裡留一張
    只有表頭的工作表沒有這個作用，只會讓人以為資料掉了。
    """
    hidden = table_columns.hidden_map(
        session, (table_columns.WEEKLY_BONUS, table_columns.WEEKLY_PERF3)
    )
    exported = exports.exported_lookup(
        session, source_kind=exports.WEEKLY,
        source_ids=[r.id for r in rows if r.id is not None],
        amount_field=amount_field,
    )
    sections, money_fields = [], set()
    for key, name, table in WEEKLY_SECTION_TABLES:
        picked = [r for r in rows if r.section == key]
        if not picked:
            continue
        sections.append(Section(
            name,
            table_columns.export_columns(table, hidden[table]),
            _weekly_table_rows(picked, exported=exported),
        ))
        money_fields |= table_columns.export_money_fields(table)
    return sections, money_fields


def _prepare_weekly_table(request: Request, session, *, format: str):
    """表格匯出要用的列。**純讀取** —— 不定案、不蓋章、不寫任何東西。

    與 CRM 那條最大的差別就在這裡：那一份按下確認會先 _finalise 這一期，因為
    上傳 CRM 的錢必須對得回一份快照。這一份是給人核對的報表，沒有那個義務 ——
    報表不該因為有人想看一眼就把一期凍起來。試算的數字會在確認頁上標明。
    """
    if format not in _MEDIA_TYPES:
        flash(request, f"不支援的匯出格式「{format}」。", "error")
        raise _Rejected

    amount_field = _chosen_amount_field(request.query_params)
    chosen, chosen_end = _chosen_period(session, request.query_params)
    stmt, _ = _weekly_query(request.query_params, chosen, chosen_end, amount_field)
    rows = session.scalars(stmt.limit(EXPORT_LIMIT)).all()
    # 與畫面同一條判斷：這一段撈不到快照列就是還沒定案，改印現算的結果
    estimated = not rows
    if estimated:
        values, _ = parse_values(WEEKLY_FILTERS, request.query_params)
        rows = filter_rows(_estimate_rows(session, chosen, chosen_end),
                           WEEKLY_FILTERS, values)[:EXPORT_LIMIT]

    # 「顯示」選了哪一區就只出哪一區 —— 跟 CRM 那一份同一條規則，也跟畫面一致
    shown = _chosen_section(request.query_params)
    if shown:
        rows = [row for row in rows if row.section == shown]

    if not rows:
        flash(request, "目前的期間與篩選條件下沒有資料可以匯出。", "error")
        raise _Rejected
    return rows, amount_field, estimated, len(rows) == EXPORT_LIMIT


def _weekly_table_summary(request, rows, *, format: str, estimated: bool) -> list[tuple]:
    shown = _chosen_section(request.query_params)
    return [
        # summary 的值是原樣輸出的純文字，不是 Markdown —— 寫 ** 只會印出星號
        ("內容", "週表的表格，給人核對用。這不是 CRM 出入金檔，不能上傳 CRM"),
        ("數字", "試算 —— 這一段還沒有快照，總表之後再改這些數字就會跟著變"
                 if estimated else "快照"),
        ("幣別", "照畫面原樣，不換匯：紅利、3%/3、業績3%、進場耗損、小計是台幣，"
                 "金額與 MT扣帳是美元。（換匯只發生在 CRM 出入金檔）"),
        ("區域", SECTION_NAMES[shown]
                 + ("（兩區都出）" if not shown else "（只出這一區，另一區不在這份檔裡）")),
        ("筆數", len(rows)),
        ("格式", f"{format}（UTF-8 帶 BOM，Excel 直接開）" if format == "csv" else format),
    ]


@router.get("/periods/table-export")
async def preview_weekly_table_export(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("export.preview"))],
    format: str = "xlsx",
):
    """確認頁。與另外兩個匯出同一套：看過才產檔，離開不留痕跡。"""
    try:
        rows, amount_field, estimated, truncated = _prepare_weekly_table(
            request, session, format=format
        )
    except _Rejected:
        return _back(request, "/periods")

    sections, money_fields = _weekly_table_sections(
        session, rows, amount_field=amount_field
    )
    # 確認頁只印得下一張表，印第一區的 —— 兩區欄位不同，疊在一起會錯位
    first = sections[0]
    return render(
        request,
        "data/export_preview.html",
        {
            "user": user,
            "subtitle": f"週表表格 · {format}",
            "back_url": _query_url(request, "/periods"),
            "back_label": "週表",
            "action_url": _query_url(request, "/periods/table-export"),
            "form_fields": [("format", format), ("expected_rows", len(rows))],
            "summary": _weekly_table_summary(
                request, rows, format=format, estimated=estimated
            ),
            "columns": [label for _, label in first.columns],
            "preview_rows": [
                [_display_cell(row.get(key), key, money_fields) for key, _ in first.columns]
                for row in first.rows[:20]
            ],
            "row_count": len(rows),
            "problems": [],
            "problem_count": 0,
            # 這份不在來源列上蓋「已匯出」，頁首那句話要跟著改 —— 照抄會讓人
            # 以為這一批錢登記出去了
            "stamps": False,
            # 這份檔不進 CRM，也不蓋章 —— 沒有「重複入帳」這回事，所以不列
            # 「先前已匯出」那一段。檔案裡的「匯出編號／檔名」兩欄照樣會印出
            # 每一列進過哪一份 CRM 檔
            "already": [],
            "already_count": 0,
            "truncated": truncated,
            "export_limit": EXPORT_LIMIT,
        },
    )


@router.post("/periods/table-export")
async def export_weekly_table(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("export.run"))],
    format: Annotated[str, Form()] = "xlsx",
    expected_rows: Annotated[int | None, Form()] = None,
):
    try:
        rows, amount_field, _estimated, _truncated = _prepare_weekly_table(
            request, session, format=format
        )
    except _Rejected:
        return _back(request, "/periods")

    if _changed_since_preview(request, expected_rows, len(rows)):
        return RedirectResponse(
            _query_url(request, "/periods/table-export"), status_code=303
        )

    sections, money_fields = _weekly_table_sections(
        session, rows, amount_field=amount_field
    )
    body = (sections_to_xlsx(sections, money_fields) if format == "xlsx"
            else sections_to_csv(sections, money_fields))
    try:
        record = exports.record_export(
            session,
            actor=user.username,
            kind=exports.DATA,
            source="periods",
            file_format=format,
            content=body,
            row_count=len(rows),
            filters=_filter_values(request.query_params),
        )
    except exports.CodeTaken as exc:
        flash(request, str(exc), "error")
        return _back(request, "/periods")

    # 這裡**刻意沒有** record_lines，也沒有把 export_code 寫回列上。
    # export_line 記的是「這筆錢進過哪一份 CRM 檔」，是防重複入帳的依據；
    # 一份給人核對的報表蓋上去，真的還沒發的錢會看起來已經發過。
    # 誰帶走了什麼仍然查得到 —— export_record 與稽核都有記。
    session.commit()
    return _download(body, fmt=format, file_name=record.file_name)
