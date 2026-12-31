"""表格有哪幾欄，以及哪幾欄不要印。

畫面與匯出共用同一份定義。總表原本有兩份 —— 畫面 10 欄寫死在模板裡、匯出 22
欄寫在路由裡 —— 兩份各改各的，遲早會出現「畫面看得到、匯出沒有」。

一欄在畫面上是一格，在匯出檔裡可能是好幾欄（畫面的「匯率」一格裡有匯率與
係數，匯出是分開的兩欄）。所以 Column.exports 是一串而不是一個：藏起「匯率」
要連係數一起藏，分開算的話畫面藏了匯率、檔案裡還留著係數，而那一欄正是用來
看匯率對不對的。

**存的是「藏起來的欄位」不是「要顯示的欄位」**：日後資料表加新欄位時，預設
是出現而不是靜靜消失。設定列還沒建立、設定裡留著已經刪掉的欄位名，兩種情況
的結果都要是「看得到」—— 空白一片的表沒有人分得出是設定造成的還是真的沒資料。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import TableColumnSetting, utcnow

CONTRACT = "contract"
WEEKLY_BONUS = "weekly_bonus"
WEEKLY_PERF3 = "weekly_perf3"

TABLE_NAMES: dict[str, str] = {
    CONTRACT: "總表",
    WEEKLY_BONUS: "週表 · 紅利區",
    WEEKLY_PERF3: "週表 · 業績 3% 區",
}


@dataclass(frozen=True)
class Column:
    """一欄。key 是設定與模板認的名字，改它等於把既有設定作廢。"""

    key: str
    label: str
    # 匯出檔裡對應的 (欄位, 表頭)。空的代表這一欄只在畫面上存在（例如總表的
    # 「來源」是手動／匯入，來源檔裡沒有這個東西）
    exports: tuple[tuple[str, str], ...] = ()
    # 預設不印。畫面放不下總表那 22 欄，少用的那些要看再打開
    hidden_by_default: bool = False
    # 只在匯出檔裡存在。人工指定的匯率與原因在畫面上是「匯率」那一格底下的
    # 小字，不是自己一欄，但匯出時要能單獨帶走
    on_screen: bool = True
    # 這一欄是金額：匯出時套金額格式，畫面上進合計列
    money: bool = False
    # 「匯出要套金額格式，但畫面不要加總」。沒給就跟著 money。
    #
    # 週表的金額(US$) 是唯一的例外：它是 micros，檔案裡不換算會寫出
    # 100000000000；但它在 weekly_payout 上不存在（值來自 contract），而
    # _weekly_totals 是對 SQL 下 SUM(sub.c[欄位]) —— 標成 money 會讓週表整頁
    # 爆 KeyError。加總本金本來也沒有意義：同一張合約每一期都出現一次。
    export_money: bool | None = None
    # 畫面上靠右對齊（class="num"）。數字欄沒對齊的話，掃一整欄金額要一格一格看
    num: bool = False


# 順序照來源檔的 A～Z，對照原檔時一眼就看得出哪一欄對哪一欄 —— 匯出欄位的
# 順序直接吃這份清單的順序，所以不要為了畫面好看重排。
#
# 預設印的那幾欄（hidden_by_default=False）合起來剛好是這個功能上線前畫面上
# 的 10 欄，順序也一樣：中間那幾欄預設都是藏的，收起來之後就接回原本的樣子。
_CONTRACT_COLUMNS: tuple[Column, ...] = (
    Column("trade_date", "進場日期", (("trade_date", "進場日期"),)),
    Column("buy_account", "買入帳號", (("buy_account", "買入帳號"),)),
    Column("sell_account", "賣出帳號", (("sell_account", "賣出帳號"),)),
    Column("client_name", "姓名", (("client_name", "姓名"),)),
    Column("amount_usd", "金額(US$)", (("amount_usd", "金額(US$)"),), money=True, num=True),
    # 金額那一格解不出美元時的原文（'HK30' 是港幣）。畫面上是「金額」格底下的
    # 小字，沒有自己的欄位；匯出時要分得開，而且**不能標成 money** ——
    # 套金額格式會把 'HK30' 當成 micros
    Column("amount_raw", "金額原文", (("amount_raw", "金額原文"),), on_screen=False),
    # 畫面上是一格「每月 22 號」或狀態文字，來源檔是分開的兩欄
    Column("bonus_day", "紅利日",
           (("bonus_day_of_month", "紅利日號數"), ("bonus_status", "狀態"))),
    Column("fx_rate", "匯率", (("fx_rate", "匯率"), ("rate_coefficient", "係數")), num=True),
    Column("bonus_days", "天數", (("bonus_days", "天數"),), hidden_by_default=True, num=True),
    Column("bonus", "紅利", (("bonus", "紅利"),), hidden_by_default=True, money=True,
           num=True),
    Column("bonus_3pct", "0.03", (("bonus_3pct", "0.03"),),
           hidden_by_default=True, money=True, num=True),
    Column("bonus_3pct_third", "3%/3", (("bonus_3pct_third", "3%/3"),),
           hidden_by_default=True, money=True, num=True),
    Column("entry_cost", "進場耗損", (("entry_cost", "進場耗損"),),
           hidden_by_default=True, money=True, num=True),
    Column("subtotal", "小計", (("subtotal", "小計"),), money=True, num=True),
    Column("amount_twd", "台幣金額", (("amount_twd", "台幣金額"),),
           hidden_by_default=True, money=True, num=True),
    Column("receipt_note", "附註", (("receipt_note", "附註"),), hidden_by_default=True),
    # 來源檔 Z 欄（WV 1392／WI 1043）。預設就印出來 —— 使用者點名要在總表上
    # 看得到它，收在開關裡等於還是沒有
    Column("doc_no", "合約帳號", (("doc_no", "合約帳號"),)),
    Column("remark", "備註", (("remark", "備註"),), hidden_by_default=True),
    # 人工指定的金額是 micros，與 amount_usd 同單位，所以自己一欄並標成 money；
    # 下面那三個是文字，混在一起會被套上金額格式
    Column("override_amount", "人工指定金額",
           (("override_amount_usd", "人工指定金額"),), money=True, on_screen=False),
    # 畫面上這三個是「匯率」格底下的小字，沒有自己的欄位；匯出時要分得開
    Column("overrides", "人工指定",
           (("override_fx_rate", "人工指定匯率"),
            ("override_rate_coefficient", "人工指定係數"),
            ("override_reason", "人工指定原因")),
           on_screen=False),
    # 編號對得回 /exports，檔名對得回手上那個檔 —— 兩個都要，少一個就查不回去
    Column("exported", "已匯出",
           (("export_code", "匯出編號"), ("export_file_name", "匯出檔名"))),
    Column("source", "來源"),
)

# 週表兩區的欄位。兩區的金額欄互斥（紅利列沒有業績3%、業績列沒有 MT 扣帳），
# 所以各自一份清單而不是共用一份再各自挑。
#
# 全部預設顯示：週表的每一欄都是對帳要看的，不像總表那樣欄位多到塞不下。
#
# **週表有兩個匯出，這份 exports 只管其中一個**：
#   - CRM 批次出入金是固定七欄（app/crm.py 的 CSV_COLUMNS，「不增不減」），
#     不走這份定義 —— 關掉一欄不會讓那個檔少一欄。
#   - 「表格原樣匯出」（給人核對的報表）走這份定義，跟畫面同一份。
#
# 幣別照畫面原樣：紅利／3%/3／業績3%／進場耗損／小計是台幣，金額與 MT扣帳是
# 美元，表頭都寫出來了。換匯只發生在 CRM 那一份（crm.TWD_FIELDS）。
#
# 匯率取 used_fx_rate 而不是合約上的 fx_rate：人工指定生效後兩者不同，而發出去
# 的錢是照 used_ 那個算的 —— 檔案裡印合約值會對不上實際金額。
_WEEKLY_RATE_EXPORTS = (("used_fx_rate", "匯率"), ("used_rate_coefficient", "係數"))
# 編號對得回 /exports，檔名對得回手上那個檔 —— 與總表的「已匯出」同一組
_WEEKLY_EXPORTED_EXPORTS = (("export_code", "匯出編號"), ("export_file_name", "匯出檔名"))

_WEEKLY_BONUS_COLUMNS: tuple[Column, ...] = (
    Column("payout_date", "發放日", (("payout_date", "發放日"),)),
    Column("trade_date", "進場日期", (("trade_date", "進場日期"),)),
    Column("buy_account", "買入帳號", (("buy_account", "買入帳號"),)),
    Column("client_name", "姓名", (("client_name", "姓名"),)),
    Column("amount_usd", "金額(US$)", (("amount_usd", "金額(US$)"),),
           num=True, export_money=True),
    # 畫面上是一格「每月 22 號」，檔案裡只要號數 —— 這一區的列本來就都是
    # 「紅利日落在本期」的，狀態文字在這裡沒有用
    Column("bonus_day", "紅利日", (("bonus_day_of_month", "紅利日號數"),)),
    Column("fx_rate", "匯率／係數", _WEEKLY_RATE_EXPORTS, num=True),
    Column("bonus", "紅利(NT$)", (("bonus", "紅利(NT$)"),), num=True, money=True),
    Column("bonus_3pct_third", "3%/3(NT$)", (("bonus_3pct_third", "3%/3(NT$)"),),
           num=True, money=True),
    Column("subtotal", "小計(NT$)", (("subtotal", "小計(NT$)"),), num=True, money=True),
    Column("mt_debit", "MT扣帳(US$)", (("mt_debit", "MT扣帳(US$)"),),
           num=True, money=True),
    Column("exported", "對帳", _WEEKLY_EXPORTED_EXPORTS),
)

_WEEKLY_PERF3_COLUMNS: tuple[Column, ...] = (
    Column("payout_date", "發放日", (("payout_date", "發放日"),)),
    Column("trade_date", "進場日期", (("trade_date", "進場日期"),)),
    Column("buy_account", "買入帳號", (("buy_account", "買入帳號"),)),
    Column("client_name", "姓名", (("client_name", "姓名"),)),
    Column("amount_usd", "金額(US$)", (("amount_usd", "金額(US$)"),),
           num=True, export_money=True),
    # 與紅利區同一組 (key, 表頭)：CSV 把兩區壓成一張表時靠 key 合併欄位，
    # 兩邊給不同的 key 會讓同一個數字散在兩欄
    Column("fx_rate", "匯率", _WEEKLY_RATE_EXPORTS, num=True),
    Column("bonus_3pct", "業績3%(NT$)", (("bonus_3pct", "業績3%(NT$)"),),
           num=True, money=True),
    Column("entry_cost", "進場耗損(NT$)", (("entry_cost", "進場耗損(NT$)"),),
           num=True, money=True),
    Column("subtotal", "小計(NT$)", (("subtotal", "小計(NT$)"),), num=True, money=True),
    Column("exported", "對帳", _WEEKLY_EXPORTED_EXPORTS),
)

TABLES: dict[str, tuple[Column, ...]] = {
    CONTRACT: _CONTRACT_COLUMNS,
    WEEKLY_BONUS: _WEEKLY_BONUS_COLUMNS,
    WEEKLY_PERF3: _WEEKLY_PERF3_COLUMNS,
}


def all_columns(table: str) -> tuple[Column, ...]:
    """這張表的全部欄位，含預設藏起來的。認不得的表回空的，不要爆 500。"""
    return TABLES.get(table, ())


def default_hidden(table: str) -> frozenset[str]:
    return frozenset(c.key for c in all_columns(table) if c.hidden_by_default)


def screen_columns(table: str, hidden: Iterable[str]) -> list[Column]:
    """畫面上要印的欄位，照定義的順序。"""
    skip = set(hidden)
    return [c for c in all_columns(table) if c.on_screen and c.key not in skip]


def export_columns(table: str, hidden: Iterable[str]) -> list[tuple[str, str]]:
    """匯出檔的 (欄位, 表頭)，攤平成一欄一個。"""
    skip = set(hidden)
    return [pair for c in all_columns(table) if c.key not in skip for pair in c.exports]


def total_fields(table: str, hidden: Iterable[str]) -> list[str]:
    """合計列要加總哪幾欄。

    只加總看得到的金額欄 —— 藏起來的欄位沒有格子可以放那個數字，而且合計列
    與表頭跑同一份欄位，格數才對得齊。

    欄位名就是 model 上的欄位名（Contract.subtotal、WeeklyPayout.bonus…），
    所以加總直接拿它去組 SQL。
    """
    return [c.key for c in screen_columns(table, hidden) if c.money]


def export_money_fields(table: str) -> set[str]:
    """匯出檔裡要套金額格式的欄位。與有沒有被藏起來無關。"""
    return {
        key
        for c in all_columns(table)
        if (c.money if c.export_money is None else c.export_money)
        for key, _ in c.exports
    }


def hidden_for(session: Session, table: str) -> frozenset[str]:
    """這張表現在藏了哪幾欄。沒有設定列時回預設值，不是「全部藏起來」。"""
    row = session.get(TableColumnSetting, table)
    if row is None:
        return default_hidden(table)
    return frozenset(row.hidden or ())


def hidden_map(session: Session, tables: Iterable[str]) -> dict[str, frozenset[str]]:
    """一次問好幾張表。週表一頁上有兩區，分開問會是兩趟。"""
    wanted = list(tables)
    rows = {
        row.table_key: frozenset(row.hidden or ())
        for row in session.scalars(
            select(TableColumnSetting).where(TableColumnSetting.table_key.in_(wanted))
        )
    }
    return {table: rows.get(table, default_hidden(table)) for table in wanted}


def save_hidden(session: Session, table: str, hidden: Iterable[str], *, actor: str) -> None:
    """寫下這張表要藏哪幾欄。不自己 commit —— 呼叫端要把它跟稽核放同一個交易。

    只收認得的欄位名：表單上送來的是什麼都有可能，存進去之後那些雜訊會跟著
    每一次讀取被帶出來。
    """
    known = {c.key for c in all_columns(table)}
    keys = sorted(set(hidden) & known)
    row = session.get(TableColumnSetting, table)
    if row is None:
        session.add(TableColumnSetting(table_key=table, hidden=keys, updated_by=actor))
        # 先落地，不然同一個交易裡的第二次 save_hidden 用 session.get 找不到
        # 這一列，會再 add 一次，commit 時撞主鍵
        session.flush()
        return
    row.hidden = keys
    row.updated_by = actor
    row.updated_at = utcnow()
