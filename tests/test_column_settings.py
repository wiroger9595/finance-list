"""欄位顯示開關：全站共用一份設定，只有系統管理與財務操作改得動。

這份設定同時決定「畫面印哪幾欄」與「總表匯出帶哪幾欄」—— 兩者共用同一份
欄位定義，不會有「畫面跟匯出對不起來」。週表匯出是 CRM 固定七欄，欄位開關
碰不到它（見 test_data_pages.py 那邊的匯出測試）。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import table_columns as cols
from app.models import AuditLog, TableColumnSetting
from tests.conftest import PASSWORD


def login(client, username="robert", password=PASSWORD):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


def form_data(*off):
    """整張設定頁原樣送出：三張表一起，勾的是現在看得到的那幾欄。

    off 裡的 (表, 欄位) 不勾 —— 就是在頁面上把那一格關掉再按儲存。
    """
    skip = set(off)
    return {
        "table": list(cols.TABLES),
        "show": [
            f"{table}:{c.key}"
            for table in cols.TABLES
            for c in cols.all_columns(table)
            if not c.hidden_by_default and (table, c.key) not in skip
        ],
    }


# ---------------------------------------------------------------- 欄位定義


def test_contract_export_order_is_unchanged_by_the_new_definition():
    """匯出欄位的順序照來源檔 A～Z，對照原檔時一眼看得出哪一欄對哪一欄。

    欄位定義搬家不能動到這個順序 —— 這份清單在搬家前是寫死的 CONTRACT_COLUMNS，
    這裡把搬家後算出來的結果跟當時那一份逐欄釘住。
    """
    assert cols.export_columns(cols.CONTRACT, hidden=()) == [
        ("trade_date", "進場日期"), ("buy_account", "買入帳號"), ("sell_account", "賣出帳號"),
        ("client_name", "姓名"), ("amount_usd", "金額(US$)"), ("amount_raw", "金額原文"),
        ("bonus_day_of_month", "紅利日號數"), ("bonus_status", "狀態"),
        ("fx_rate", "匯率"), ("rate_coefficient", "係數"), ("bonus_days", "天數"),
        ("bonus", "紅利"), ("bonus_3pct", "0.03"), ("bonus_3pct_third", "3%/3"),
        ("entry_cost", "進場耗損"), ("subtotal", "小計"), ("amount_twd", "台幣金額"),
        ("receipt_note", "附註"), ("doc_no", "合約帳號"), ("remark", "備註"),
        ("override_amount_usd", "人工指定金額"),
        ("override_fx_rate", "人工指定匯率"), ("override_rate_coefficient", "人工指定係數"),
        ("override_reason", "人工指定原因"),
        ("export_code", "匯出編號"), ("export_file_name", "匯出檔名"),
    ]


def test_default_screen_columns_are_what_the_page_shows_today():
    """預設值＝上線前畫面上那幾欄，再加合約帳號（使用者點名要看的那一欄）。

    其餘維持原狀：順序一樣，中間那幾欄照舊收在開關裡。
    """
    default = cols.default_hidden(cols.CONTRACT)
    assert [c.key for c in cols.screen_columns(cols.CONTRACT, default)] == [
        "trade_date", "buy_account", "sell_account", "client_name", "amount_usd",
        "bonus_day", "fx_rate", "subtotal", "doc_no", "exported", "source",
    ]


def test_hidden_column_drops_out_of_both_screen_and_export():
    hidden = ("subtotal",)
    assert "subtotal" not in [c.key for c in cols.screen_columns(cols.CONTRACT, hidden)]
    assert ("subtotal", "小計") not in cols.export_columns(cols.CONTRACT, hidden)


def test_one_screen_column_can_carry_several_export_fields():
    """畫面上的「匯率」一格裡有匯率與係數，匯出是兩欄 —— 藏起來要一起藏。

    分開來算的話，畫面藏了匯率、匯出還留著係數，而那一欄正是看匯率對不對的
    依據。
    """
    keys = [key for key, _ in cols.export_columns(cols.CONTRACT, hidden=("fx_rate",))]
    assert "fx_rate" not in keys and "rate_coefficient" not in keys


def test_unknown_keys_in_the_setting_are_ignored():
    """舊設定留著已經刪掉的欄位名時，不要整頁爆掉 —— 當它不存在就好。"""
    assert cols.screen_columns(cols.CONTRACT, hidden=("no-such-column",)) == \
        cols.screen_columns(cols.CONTRACT, hidden=())


def test_columns_hidden_by_default_are_off_until_someone_turns_them_on():
    """紅利、台幣金額這些預設不印 —— 畫面放不下 22 欄。"""
    visible = [c.key for c in cols.screen_columns(
        cols.CONTRACT, cols.default_hidden(cols.CONTRACT))]
    assert "bonus" not in visible and "amount_twd" not in visible
    assert "bonus" in [c.key for c in cols.all_columns(cols.CONTRACT)]


def test_weekly_sections_each_have_their_own_column_list():
    """紅利區有 MT 扣帳、業績區沒有 —— 兩區的金額欄本來就互斥。"""
    bonus = [c.key for c in cols.all_columns(cols.WEEKLY_BONUS)]
    perf3 = [c.key for c in cols.all_columns(cols.WEEKLY_PERF3)]
    assert "mt_debit" in bonus and "mt_debit" not in perf3
    assert "bonus_3pct" in perf3 and "bonus_3pct" not in bonus


def test_weekly_columns_carry_export_fields_for_the_table_export():
    """週表的「表格原樣匯出」跟畫面吃同一份欄位定義。

    （CRM 出入金那一份是固定七欄，見 crm.CSV_COLUMNS —— 欄位開關碰不到它，
    兩個匯出是兩回事。）
    """
    pairs = cols.export_columns(cols.WEEKLY_BONUS, hidden=())
    assert ("payout_date", "發放日") in pairs
    assert ("mt_debit", "MT扣帳(US$)") in pairs


def test_hiding_a_weekly_column_drops_it_from_the_table_export_too():
    """畫面藏起來的欄位不會留在檔案裡 —— 跟總表同一條規則。"""
    pairs = cols.export_columns(cols.WEEKLY_BONUS, hidden={"mt_debit"})
    assert all(key != "mt_debit" for key, _ in pairs)


def test_the_weekly_rate_cell_exports_as_rate_and_coefficient():
    """畫面上匯率與係數擠在同一格，匯出要分得開 —— 跟總表同一個做法。"""
    pairs = cols.export_columns(cols.WEEKLY_BONUS, hidden=())
    assert ("used_fx_rate", "匯率") in pairs
    assert ("used_rate_coefficient", "係數") in pairs


def test_weekly_money_columns_are_marked_for_formatting():
    """台幣欄也要套固定小數位。不標的話 micros 會原樣寫進檔案。"""
    money = cols.export_money_fields(cols.WEEKLY_BONUS)
    assert {"bonus", "subtotal", "mt_debit"} <= money


def test_the_weekly_principal_is_formatted_in_the_export_but_never_totalled():
    """金額(US$) 是 micros，匯出要換算；但它**不能**進畫面的合計列。

    那一欄在 weekly_payout 上不存在（值來自 contract），_weekly_totals 會對
    合計欄位下 SUM(sub.c[欄位])，標成 money 的話週表整頁會爆 KeyError。
    加總本金本來也沒有意義 —— 同一張合約每一期都會出現一次。
    """
    assert "amount_usd" in cols.export_money_fields(cols.WEEKLY_BONUS)
    assert "amount_usd" not in cols.total_fields(cols.WEEKLY_BONUS, hidden=())


# ---------------------------------------------------------------- 設定的讀寫


def test_reading_the_setting_before_anyone_saves_gives_the_defaults(session):
    """沒有設定列時不是「全部藏起來」，是「照預設」。

    失敗方向要是「看得到」：空白一片的表沒有人分得出是設定壞了還是真的沒資料。
    """
    assert cols.hidden_for(session, cols.CONTRACT) == frozenset(
        c.key for c in cols.all_columns(cols.CONTRACT) if c.hidden_by_default
    )


def test_saving_then_reading_round_trips(session):
    cols.save_hidden(session, cols.CONTRACT, {"subtotal"}, actor="robert")
    session.commit()
    assert cols.hidden_for(session, cols.CONTRACT) == frozenset({"subtotal"})


def test_saving_twice_updates_the_same_row(session):
    cols.save_hidden(session, cols.CONTRACT, {"subtotal"}, actor="robert")
    cols.save_hidden(session, cols.CONTRACT, {"remark"}, actor="eda")
    session.commit()
    rows = session.scalars(select(TableColumnSetting)).all()
    assert len(rows) == 1 and rows[0].updated_by == "eda"


# ---------------------------------------------------------------- 設定頁權限


@pytest.mark.parametrize("role", ["admin", "operator"])
def test_accounting_and_admin_can_open_the_settings_page(client, make_user, role):
    make_user("someone", role=role)
    login(client, "someone")
    assert client.get("/settings/columns").status_code == 200


@pytest.mark.parametrize("role", ["reviewer", "viewer"])
def test_everyone_else_is_refused(client, make_user, role):
    make_user("someone", role=role)
    login(client, "someone")
    assert client.get("/settings/columns").status_code == 403
    assert client.post("/settings/columns", data={"table": cols.CONTRACT}).status_code == 403


def test_saving_from_the_page_hides_the_column_and_writes_audit(client, session, make_user):
    """沒動到的那兩張表不留稽核 —— 一次送三張，紀錄只有真的改過的那一張。"""
    make_user("eda", role="operator")
    login(client, "eda")
    # 表單送的是「要顯示的欄位」（勾起來的 checkbox），存下來的是沒被勾的那些
    response = client.post("/settings/columns",
                           data=form_data((cols.CONTRACT, "subtotal")),
                           follow_redirects=False)
    assert response.status_code == 303
    assert "subtotal" in cols.hidden_for(session, cols.CONTRACT)
    entry = session.scalars(select(AuditLog).where(AuditLog.action == "column.update")).one()
    assert entry.actor == "eda" and entry.object_id == cols.CONTRACT


def test_one_save_covers_all_three_tables(client, session, make_user):
    """一頁一顆儲存：按一次要把三張表的勾選一起存進去。"""
    make_user("eda", role="operator")
    login(client, "eda")
    client.post("/settings/columns",
                data=form_data((cols.CONTRACT, "remark"),
                               (cols.WEEKLY_BONUS, "mt_debit"),
                               (cols.WEEKLY_PERF3, "entry_cost")),
                follow_redirects=False)
    assert "remark" in cols.hidden_for(session, cols.CONTRACT)
    assert "mt_debit" in cols.hidden_for(session, cols.WEEKLY_BONUS)
    assert "entry_cost" in cols.hidden_for(session, cols.WEEKLY_PERF3)


def test_the_same_column_name_in_two_tables_stays_apart(client, session, make_user):
    """總表與週表都有 subtotal —— 關掉總表那一欄不能順手把週表的也關掉。"""
    make_user("eda", role="operator")
    login(client, "eda")
    client.post("/settings/columns", data=form_data((cols.CONTRACT, "subtotal")),
                follow_redirects=False)
    assert "subtotal" in cols.hidden_for(session, cols.CONTRACT)
    assert "subtotal" not in cols.hidden_for(session, cols.WEEKLY_BONUS)


def test_an_empty_table_blocks_the_whole_save(client, session, make_user):
    """有一張表被清空就整批不存 —— 存一半的話哪幾張進去了只能回頭一張張看。"""
    make_user("eda", role="operator")
    login(client, "eda")
    data = form_data((cols.WEEKLY_BONUS, "mt_debit"))
    data["show"] = [v for v in data["show"] if not v.startswith(f"{cols.CONTRACT}:")]
    client.post("/settings/columns", data=data, follow_redirects=False)
    assert "mt_debit" not in cols.hidden_for(session, cols.WEEKLY_BONUS)
    assert session.scalars(select(TableColumnSetting)).all() == []


def test_a_table_cannot_be_emptied_completely(client, session, make_user):
    """一欄都不留的話畫面上只剩表頭，沒有人看得出那是設定造成的。"""
    make_user("eda", role="operator")
    login(client, "eda")
    client.post("/settings/columns", data={"table": cols.CONTRACT, "show": []},
                follow_redirects=False)
    assert cols.hidden_for(session, cols.CONTRACT) != frozenset(
        c.key for c in cols.all_columns(cols.CONTRACT)
    )


def test_saving_an_unknown_table_changes_nothing(client, session, make_user):
    make_user("eda", role="operator")
    login(client, "eda")
    response = client.post("/settings/columns", data={"table": "nope"},
                           follow_redirects=False)
    assert response.status_code == 303
    assert session.scalars(select(TableColumnSetting)).all() == []


def test_the_nav_only_shows_the_link_to_people_who_can_use_it(client, make_user):
    make_user("eda", role="operator")
    login(client, "eda")
    assert "/settings/columns" in client.get("/contracts").text
    client.post("/logout")
    make_user("vera", role="viewer")
    login(client, "vera")
    assert "/settings/columns" not in client.get("/contracts").text


def test_the_raw_amount_is_not_formatted_as_money():
    """'HK30' 套金額格式會變成天文數字或當場爆掉 —— 它是文字，不是 micros。"""
    money = cols.export_money_fields(cols.CONTRACT)
    assert "amount_raw" not in money
    assert "override_amount_usd" in money
