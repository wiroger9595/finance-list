from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

import pytest
from sqlalchemy import func, select

from app.models import (
    Contract, ImportBatch, SourceProfile, WeeklyPayout, WeeklyReport,
)


def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


def rows_of(body: str) -> str:
    """只有表格那一塊的 HTML。

    篩選列上的「帳號或姓名」會把資料庫裡現有的帳號與姓名全部列進 datalist 讓人
    挑，所以「整頁文字裡有沒有這個帳號」不再等於「這一列有沒有被畫出來」。
    判斷列在不在要看表格，判斷控制項在不在才看整頁。
    """
    return body.split("data-table", 1)[-1]


def download_contracts(client, **params):
    """總表匯出也是兩段式：先看確認頁，再按確認。"""
    query = urlencode(params)
    client.get(f"/contracts/export?{query}")
    return client.post(f"/contracts/export?{query}", data=params, follow_redirects=False)


# fixture 的三列橫跨兩份快照（12/12～12/18 與 12/19～12/25），而不帶期間時
# 畫面停在本期 —— 跟 fixture 的日期無關。要看全部的測試一律帶這一段
SPAN = {"period": "2026-12-12", "period_end": "2026-12-25"}
PERIODS = f"/periods?period={SPAN['period']}&period_end={SPAN['period_end']}"


def download(client, **params):
    """走完兩段式匯出：先看確認頁，再按確認。回傳實際的檔案回應。

    篩選條件走 query string（路由讀的是 query_params），格式與金額欄走表單，
    跟畫面上那張表單一樣。
    """
    query = urlencode({**SPAN, **params})
    client.get(f"/periods/export?{query}")
    return client.post(f"/periods/export?{query}", data=params, follow_redirects=False)


@pytest.fixture
def data(session):
    """兩張合約，三列發放，橫跨兩份快照。

    金額刻意用台幣的量級（小計六萬多塊），因為快照上那幾欄本來就是台幣 ——
    匯出時會用 used_fx_rate 換回美元，用美元的量級擺進來會看不出換算有沒有做。
    """
    session.add(SourceProfile(code="w", name="W", file_kind="xlsm", header_row=1))
    # 先落地：ImportBatch 與 SourceProfile 之間沒有 ORM relationship，只有 FK 欄位，
    # 同一個 flush 裡的插入順序不保證，會隨測試順序撞 FOREIGN KEY constraint
    session.flush()
    batch = ImportBatch(filename="w.xlsm", file_sha256="x" * 64, file_size=1,
                        profile_code="w", status="committed", uploaded_by="robert")
    session.add(batch)
    session.flush()

    a = Contract(buy_account="22168", trade_date=date(2026, 12, 21), sell_account="22169",
                 client_name="素", amount_usd=100_000_000_000, bonus_day_of_month=22,
                 fx_rate="32.19")
    b = Contract(buy_account="22501", trade_date=date(2026, 11, 13), sell_account="22502",
                 client_name="憶3", amount_usd=20_000_000_000, bonus_day_of_month=14,
                 fx_rate="31.74")
    session.add_all([a, b])
    session.flush()

    # 兩份快照。沒帶期間時畫面停在本期（見 SPAN），兩份都不會自己出現
    older = WeeklyReport(period_start=date(2026, 12, 12), period_end=date(2026, 12, 18),
                         rule_version="v1", generated_by="robert", line_count=2,
                         subtotal_twd=79_054_000_000)
    newer = WeeklyReport(period_start=date(2026, 12, 19), period_end=date(2026, 12, 25),
                         rule_version="v1", generated_by="robert", line_count=1,
                         subtotal_twd=65_000_000_000)
    session.add_all([older, newer])
    session.flush()
    session.add_all([
        WeeklyPayout(contract_id=a.id, report_id=older.id,
                     period_start=date(2026, 12, 12), period_end=date(2026, 12, 18),
                     section="bonus", payout_date=date(2026, 12, 14),
                     bonus=98_865_000_000, subtotal=65_910_000_000,
                     used_fx_rate="32.19", used_rate_coefficient="20"),
        WeeklyPayout(contract_id=b.id, report_id=older.id,
                     period_start=date(2026, 12, 12), period_end=date(2026, 12, 18),
                     section="bonus", payout_date=date(2026, 12, 14),
                     bonus=19_716_000_000, subtotal=13_144_000_000,
                     mt_debit=600_000_000,
                     used_fx_rate="31.74", used_rate_coefficient="20"),
        WeeklyPayout(contract_id=a.id, report_id=newer.id,
                     period_start=date(2026, 12, 19), period_end=date(2026, 12, 25),
                     section="bonus", payout_date=date(2026, 12, 22),
                     bonus=98_000_000_000, subtotal=65_000_000_000,
                     used_fx_rate="32.19", used_rate_coefficient="20"),
    ])
    session.commit()
    return batch


def test_both_pages_require_login(client):
    for path in ("/contracts", "/periods"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == f"/login?next={path}"


def test_contracts_page_lists_every_contract(client, user, data):
    login(client)
    page = client.get("/contracts")
    assert "22168" in page.text and "22501" in page.text
    assert "素" in page.text
    # 金額還原成 USD，不是 micros
    assert "100000.00" in page.text
    assert "1000000000" not in page.text


def test_contracts_are_newest_first(client, user, data):
    login(client)
    body = client.get("/contracts").text
    assert body.index("22168") < body.index("22501")


def test_contracts_page_has_no_date_box_that_does_not_filter(client, user, data):
    """總表上的日期框一定要是會篩這張表的那一組。

    原本頁首還放了週表的期間入口（送去 /periods 的另一張 form），於是畫面上
    有兩組日期：排在最上面的那組按了表格不動。進週表走導覽列就夠了。
    """
    login(client)
    body = client.get("/contracts").text
    assert 'action="/periods"' not in body
    assert 'name="trade_date.from"' in body


def test_contracts_keyword_matches_account_or_name(client, user, data):
    login(client)
    assert "22501" not in rows_of(client.get("/contracts?q=22168").text)
    assert "22168" not in rows_of(client.get("/contracts?q=憶3").text)


def test_periods_page_lists_payouts_with_contract_details(client, user, data):
    login(client)
    page = client.get(PERIODS)
    # 期間發放要看得到它屬於哪張合約
    assert "22168" in page.text and "素" in page.text
    assert "2026-12-12" in page.text
    assert "600.00" in page.text  # MT扣帳


def test_periods_can_be_filtered_by_period(client, user, data):
    login(client)
    page = client.get("/periods?period=2026-12-19&period_end=2026-12-25")
    assert "2026-12-19" in page.text
    # 它的發放日是 12-14，不在這一段
    assert "22501" not in rows_of(page.text)


def test_periods_offers_every_period_as_an_option(client, user, data):
    login(client)
    page = client.get(PERIODS)
    assert "2026-12-12" in page.text and "2026-12-19" in page.text


def test_empty_pages_say_so(client, user):
    login(client)
    assert "還沒有" in client.get("/contracts").text
    assert "還沒有" in client.get(PERIODS).text


def test_contracts_export_xlsx(client, user, data):
    import io

    import openpyxl

    login(client)
    response = download_contracts(client, format="xlsx")
    assert response.status_code == 200
    assert "spreadsheetml" in response.headers["content-type"]
    assert "contracts" in response.headers["content-disposition"]

    wb = openpyxl.load_workbook(io.BytesIO(response.content))
    # 一個紅利日一張工作表
    assert wb.sheetnames == ["每月 14 號 non export", "每月 22 號 non export"]
    assert wb["每月 22 號 non export"].cell(row=2, column=2).value == "22168"


def test_periods_export_is_crm_format(client, user, data):
    """期間頁匯出的就是能上傳 CRM 的七欄檔，不是給人看的報表。"""
    login(client)
    response = download(client, format="csv")
    assert response.status_code == 200
    raw = response.content
    assert not raw.startswith(b"\xef\xbb\xbf")      # CRM 要 UTF-8 不帶 BOM
    lines = raw.decode("utf-8").splitlines()
    assert lines[0] == "direction,target,user_email,account_number,amount,principal_channel,note"
    # target 固定 trading：帳號填買入帳號、email 留空
    assert ",trading,,22168," in lines[1]
    # note 帶期間與金額欄名，審核的人才知道這筆是哪一期的什麼錢
    # 列的順序是發放日，所以第一列是 12-14 那一期的；金額是台幣小計 65910
    # 用那一列的匯率 32.19 換回來的美元，不是台幣數字
    assert lines[1] == "credit,trading,,22168,2047.53,profit,2026-12-12~2026-12-18 小計"
    # 檔名帶日期與時分秒，對得回 /exports 那一筆
    import re
    assert re.search(r'filename="crm-\d{8}-\d{6}-\d{3}\.csv"',
                     response.headers["content-disposition"])


def test_export_respects_the_current_filter(client, user, data):
    login(client)
    text = download_contracts(client, format="csv", q="22501").content.decode("utf-8-sig")
    assert "22501" in text and "22168" not in text


def test_period_export_respects_the_period_filter(client, user, data):
    """匯出沿用上面那兩個日期 —— 畫面看到哪一段，出的就是哪一段。"""
    login(client)
    text = client.get(
        "/periods/export?period=2026-12-19&period_end=2026-12-25&format=csv"
    ).content.decode("utf-8-sig")
    assert "22168" in text
    assert "22501" not in text  # 它的發放日是 12-14，不在這一段


def test_every_export_is_audited(client, user, data, session):
    """誰把客戶資料帶走了，要問得出來。

    匯出的是姓名與交易帳號，所以不只記「有人匯出」，連當下的篩選條件都要留 ——
    只知道某人匯出了三列，不知道是哪三列，查不出什麼。
    """
    from app.models import AuditLog

    login(client)
    download_contracts(client, format="csv", q="22501")
    download(client, format="xlsx")

    logs = session.scalars(
        select(AuditLog).where(AuditLog.action == "export.create").order_by(AuditLog.id)
    ).all()
    assert len(logs) == 2
    by_source = {log.detail["source"]: log for log in logs}

    contract_log = by_source["contracts"]
    assert contract_log.actor == "robert"
    assert contract_log.detail["format"] == "csv"
    assert contract_log.detail["filters"] == {"q": "22501"}
    assert contract_log.detail["rows"] == 1

    crm_log = by_source["periods"]
    assert crm_log.detail["format"] == "xlsx"
    # 期間也是條件 —— 不記的話事後看不出這份檔涵蓋哪一段
    assert crm_log.detail["filters"] == {"period": "2026-12-12", "period_end": "2026-12-25"}
    assert crm_log.detail["amount_field"] == "subtotal"
    # 每一筆都對得回一個匯出編號
    assert all(log.object_id.startswith("EX-") for log in logs)


def test_export_shows_up_in_the_export_log(client, user, data):
    """匯出完要在 /exports 看得到，不然沒人知道這份檔是哪來的。"""
    login(client)
    response = download(client, format="csv")
    file_name = response.headers["content-disposition"].split('filename="')[1].rstrip('"')

    page = client.get("/exports").text
    assert file_name in page
    assert "CRM 出入金" in page
    assert "4480.91" in page         # 三列小計換成美元加起來


def test_filter_by_export_status(client, user, data):
    """週表可以只看沒出過的 —— 匯出沿用篩選，所以這同時也是排除重複的方法。

    「出過沒」是針對目前選的金額欄問的：用 MT 扣帳匯出過的列，在小計那一欄
    仍然是尚未匯出 —— 那是兩筆不同的錢。
    """
    login(client)
    download(client, format="csv", amount_field="mt_debit")   # 只有一列有 MT 扣帳

    not_yet = rows_of(client.get(f"{PERIODS}&exported=no&amount_field=mt_debit").text)
    assert "22501" not in not_yet       # 那列的 MT 扣帳出過了，被篩掉
    assert "22168" in not_yet

    already = rows_of(client.get(f"{PERIODS}&exported=yes&amount_field=mt_debit").text)
    assert "22501" in already
    assert "22168" not in already

    # 換成小計：MT 扣帳出過不代表小計出過，一列都不該被篩掉
    by_subtotal = rows_of(client.get(f"{PERIODS}&exported=no&amount_field=subtotal").text)
    assert "22501" in by_subtotal and "22168" in by_subtotal
    none_yet = rows_of(client.get(f"{PERIODS}&exported=yes&amount_field=subtotal").text)
    assert "22501" not in none_yet and "22168" not in none_yet


def test_export_skips_rows_that_already_went_out(client, user, data, session):
    """帶著 exported=no 匯出，出過的那些不會再出現在檔裡。"""

    login(client)
    first = download(client, format="csv")              # 三列小計全出
    assert len(first.content.decode("utf-8").strip().splitlines()) == 1 + 3

    # 再匯一次，這次排除出過的 —— 一列都不該剩
    again = download(client, format="csv", exported="no")
    assert again.status_code == 303                     # 沒有東西可匯，導回去

    session.expire_all()
    stamps = {p.export_file_name for p in session.scalars(select(WeeklyPayout)).all()}
    assert len(stamps) == 1                             # 沒有人被第二份檔蓋過章


def test_preview_offers_a_one_click_exclude(client, user, data):
    login(client)
    download(client, format="csv", amount_field="mt_debit")

    page = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv&amount_field=mt_debit").text
    assert "排除這 1 列" in page
    assert "exported=no" in page


def test_contracts_get_stamped_too(client, user, data, session):
    """總表匯出也要留下是哪一次匯出 —— 客戶姓名與帳號被帶走過，要查得到。"""
    from app.models import Contract, ExportRecord

    login(client)
    response = download_contracts(client, format="csv")
    file_name = response.headers["content-disposition"].split('filename="')[1].rstrip('"')

    session.expire_all()
    stamped = session.scalars(select(Contract)).all()
    assert len(stamped) == 2
    assert all(c.export_file_name == file_name for c in stamped)

    record = session.scalar(
        select(ExportRecord).where(ExportRecord.code == stamped[0].export_code)
    )
    assert record.kind == "data"            # 總表不是 CRM 出入金
    assert record.row_count == 2
    assert record.amount_field is None


def test_contracts_preview_writes_nothing(client, user, data, session):
    from app.models import Contract, ExportRecord

    login(client)
    page = client.get("/contracts/export?format=csv")
    assert page.status_code == 200
    assert "確認並下載" in page.text
    assert "不是 CRM 出入金檔" in page.text

    session.expire_all()
    assert session.scalars(select(ExportRecord)).all() == []
    assert session.scalars(
        select(Contract).where(Contract.export_code.is_not(None))
    ).all() == []


def test_contracts_page_shows_and_filters_export_status(client, user, data):
    login(client)
    assert "尚未匯出" in client.get("/contracts").text

    download_contracts(client, format="csv", q="22501")     # 只匯出一張

    page = client.get("/contracts").text
    assert "EX-" in page
    assert "尚未匯出" in page                                # 另一張還沒出過
    assert "22168" not in rows_of(client.get("/contracts?exported=yes").text)
    assert "22501" not in rows_of(client.get("/contracts?exported=no").text)


def test_two_amount_fields_do_not_block_each_other(client, user, data, session):
    """小計出過了，不能害 MT 扣帳漏發。

    這是「一列只記得住一次匯出」最危險的後果：匯完小計之後那些列變成
    「已匯出」，操作者照提示用「只匯沒出過的」再匯 MT 扣帳，那一列會被整批
    濾掉 —— 錢就這樣漏掉，而且畫面上看起來一切正常。
    """
    login(client)
    first = download(client, format="csv", amount_field="subtotal")
    assert len(first.content.decode("utf-8").strip().splitlines()) == 1 + 3

    out = download(client, format="csv", amount_field="mt_debit", exported="no")
    assert out.status_code == 200
    rows = out.content.decode("utf-8").strip().splitlines()[1:]
    assert len(rows) == 1
    assert "600.00" in rows[0]


def test_each_amount_field_keeps_its_own_export_record(client, user, data, session):
    """兩次匯出的關聯都要留著，後面那次不能蓋掉前面那次。"""
    from app.models import ExportLine

    login(client)
    download(client, format="csv", amount_field="subtotal")
    download(client, format="csv", amount_field="mt_debit")

    session.expire_all()
    lines = session.scalars(select(ExportLine).order_by(ExportLine.id)).all()
    by_field = {}
    for line in lines:
        by_field.setdefault(line.amount_field, []).append(line)
    assert len(by_field["subtotal"]) == 3
    assert len(by_field["mt_debit"]) == 1
    # 兩次匯出各有各的編號，都還查得到
    assert len({line.export_code for line in lines}) == 2


def test_export_is_cancelled_when_the_numbers_moved(client, user, data, session):
    """確認頁看到的筆數與實際產出的不一致就不準匯出。"""
    from app.models import ExportRecord

    login(client)
    client.get(f"/periods/export?{urlencode(SPAN)}&format=csv")
    response = client.post(
        f"/periods/export?{urlencode(SPAN)}&format=csv",
        data={"format": "csv", "amount_field": "subtotal",
              "expected_rows": 99, "expected_net": 0},
        follow_redirects=False,
    )
    assert response.status_code == 303
    session.expire_all()
    assert session.scalars(select(ExportRecord)).all() == []
    assert "資料在你確認之前變了" in client.get(PERIODS).text


def test_contracts_preview_shows_money_not_micros(client, user, data):
    """確認頁的用途就是核對金額，印出 micros 等於整個關卡失效。"""
    login(client)
    page = client.get("/contracts/export?format=csv").text
    assert "100000.00" in page
    assert "100000000000" not in page


def test_crm_xlsx_is_not_named_like_an_uploadable_file(client, user, data):
    """同樣七欄的 xlsx 上傳不了 CRM，檔名不能讓人以為可以。"""
    login(client)
    response = download(client, format="xlsx")
    assert "crm-review-" in response.headers["content-disposition"]
    assert download(client, format="csv").headers["content-disposition"].count("crm-review") == 0


def test_total_is_net_not_gross(client, user, data, session):
    """一批有進有出時，毛額不是任何人在意的數字。"""
    from app.models import ExportRecord

    row = session.scalars(select(WeeklyPayout).order_by(WeeklyPayout.id)).first()
    row.subtotal = -5_000_000_000           # 這期是扣回
    session.commit()

    login(client)
    download(client, format="csv", amount_field="subtotal")
    session.expire_all()
    record = session.scalar(select(ExportRecord))
    # 三列各自用自己的匯率換成美元再加總：
    # -5000/32.19 + 13144/31.74 + 65000/32.19
    assert record.total_micros == 2_278_047_580


def test_preview_writes_nothing(client, user, data, session):
    """按了匯出又反悔，不能留下任何痕跡。

    瀏覽器在存檔視窗按取消，伺服器這邊收不到任何訊號 —— 所以登記與蓋章都
    不能發生在「按下匯出」的當下，要等使用者在確認頁再按一次。
    """
    from app.models import AuditLog, ExportRecord

    login(client)
    page = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv")
    assert page.status_code == 200
    assert "確認並下載" in page.text
    assert "4480.91" in page.text            # 總額先看得到（已換成美元）

    session.expire_all()
    assert session.scalars(select(ExportRecord)).all() == []
    assert session.scalars(
        select(WeeklyPayout).where(WeeklyPayout.export_file_name.is_not(None))
    ).all() == []
    assert session.scalars(
        select(AuditLog).where(AuditLog.action == "export.create")
    ).all() == []


def test_preview_warns_about_rows_that_already_went_out(client, user, data):
    """同一批錢第二次要出去時，確認頁要講出來它上次出現在哪一份檔。"""
    login(client)
    first = download(client, format="csv", amount_field="mt_debit")
    file_name = first.headers["content-disposition"].split('filename="')[1].rstrip('"')

    page = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv&amount_field=mt_debit").text
    assert "先前已經匯出過" in page
    assert "重複入帳" in page
    assert file_name in page


def test_preview_refuses_to_offer_the_button_when_rows_are_invalid(client, user, data, session):
    from app.models import Contract

    session.query(Contract).filter_by(buy_account="22168").update({"buy_account": ""})
    session.commit()

    login(client)
    page = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv").text
    assert "不符合 CRM 的欄位規則" in page
    assert "account_number 必填" in page
    assert "<button type=\"submit\" disabled>" in page


def test_exported_rows_get_stamped_with_the_file_name(client, user, data, session):
    """匯出成功後，出現在檔裡的每一期都要記下自己在哪一份檔。"""
    from app.models import ExportRecord

    login(client)
    response = download(client, format="csv", amount_field="mt_debit")
    file_name = response.headers["content-disposition"].split('filename="')[1].rstrip('"')

    session.expire_all()
    stamped = session.scalars(
        select(WeeklyPayout).where(WeeklyPayout.export_file_name.is_not(None))
    ).all()
    # 只有一列有 MT 扣帳，所以只有那一列被蓋章
    assert len(stamped) == 1
    assert stamped[0].export_file_name == file_name
    assert stamped[0].mt_debit == 600_000_000
    # 編號對得回 export_record，拿得到那次匯出的筆數、總額與確認狀態
    record = session.scalar(
        select(ExportRecord).where(ExportRecord.code == stamped[0].export_code)
    )
    assert record.file_name == file_name
    assert record.row_count == 1
    assert record.amount_field == "mt_debit"


def test_period_page_shows_the_export_code(client, user, data, session):
    """畫面上看得到是哪一次匯出，不必去翻 DB。"""
    from app.models import ExportRecord

    login(client)
    download(client, format="csv", amount_field="mt_debit")

    code = session.scalar(select(ExportRecord.code))
    assert code.startswith("EX-")
    # 要在同一個金額欄底下才看得到它出過
    assert code in client.get(f"{PERIODS}&amount_field=mt_debit").text
    assert code not in client.get(f"{PERIODS}&amount_field=subtotal").text


def test_preview_names_the_earlier_export(client, user, data, session):
    from app.models import ExportRecord

    login(client)
    download(client, format="csv", amount_field="mt_debit")
    code = session.scalar(select(ExportRecord.code))

    page = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv&amount_field=mt_debit").text
    assert "先前的匯出" in page
    assert code in page


def test_rows_left_out_of_the_file_stay_unmarked(client, user, data, session):
    """沒進到檔裡的列不能被蓋章，否則下次就以為它出過了。"""

    login(client)
    download(client, format="csv", amount_field="mt_debit")

    session.expire_all()
    unmarked = session.scalars(
        select(WeeklyPayout).where(WeeklyPayout.export_file_name.is_(None))
    ).all()
    assert len(unmarked) == 2
    assert all(p.mt_debit is None for p in unmarked)


def test_period_page_shows_which_rows_went_out(client, user, data):
    login(client)
    assert "尚未匯出" in client.get(PERIODS).text

    download(client, format="csv", amount_field="mt_debit")
    page = client.get(f"{PERIODS}&amount_field=mt_debit").text
    assert "crm-" in page            # 出過的那列顯示檔名
    assert "尚未匯出" in page        # 另外兩列還是空的


def test_a_blocked_export_stamps_nothing(client, user, data, session):
    """驗證沒過就沒有檔送出去，不能留下「出過了」的痕跡。"""
    from app.models import Contract

    session.query(Contract).filter_by(buy_account="22168").update({"buy_account": ""})
    session.commit()

    login(client)
    download(client, format="csv")

    session.expire_all()
    assert session.scalars(
        select(WeeklyPayout).where(WeeklyPayout.export_file_name.is_not(None))
    ).all() == []


def test_refused_export_is_not_audited(client, user, data, session):
    """沒產出檔案就沒有東西被帶走，別在稽核軌跡裡留假事件。"""
    from app.models import AuditLog

    login(client)
    download_contracts(client, format="pdf")
    assert session.scalars(
        select(AuditLog).where(AuditLog.action == "export.create")
    ).all() == []


def test_export_uses_the_chosen_amount_field(client, user, data):
    """金額取哪一欄由畫面決定 —— 只有一列有 MT 扣帳，就只出那一列。"""
    login(client)
    text = download(client, format="csv", amount_field="mt_debit").content.decode("utf-8")
    rows = text.strip().splitlines()[1:]
    assert len(rows) == 1
    assert rows[0] == "credit,trading,,22501,600.00,profit,2026-12-12~2026-12-18 MT扣帳"


def test_rows_without_an_amount_are_left_out(client, user, data):
    """金額是空的那一期不是一筆出入金，不該變成 amount=0 的列。"""
    login(client)
    text = download(client, format="csv").content.decode("utf-8")
    assert len(text.strip().splitlines()) == 1 + 3      # 三列都有小計
    assert ",0.00," not in text


def test_export_is_blocked_when_a_row_breaks_the_rules(client, user, data, session):
    """有任何一列不合規就整批不給匯出（需求第 6 節）。

    這裡把帳號清空來製造違規 —— trading 必須有 account_number。
    """
    from app.models import AuditLog, Contract

    session.query(Contract).filter_by(buy_account="22168").update({"buy_account": ""})
    session.commit()

    login(client)
    response = download(client, format="csv")
    assert response.status_code == 303
    assert "/periods" in response.headers["location"]
    # 擋下來就不該留下匯出紀錄
    assert session.scalars(
        select(AuditLog).where(AuditLog.action == "export.create")
    ).all() == []

    page = client.get(PERIODS).text
    assert "不符合 CRM 的欄位規則" in page
    assert "account_number 必填" in page


def test_export_says_so_when_the_chosen_field_is_all_empty(client, user, data):
    login(client)
    response = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv&amount_field=entry_cost",
                          follow_redirects=False)
    assert response.status_code == 303
    assert "沒有任何金額可以匯出" in client.get(PERIODS).text


def test_unknown_amount_field_is_refused(client, user, data):
    login(client)
    response = client.get(f"/periods/export?{urlencode(SPAN)}&format=csv&amount_field=rm -rf",
                          follow_redirects=False)
    assert response.status_code == 303
    assert "不支援的金額欄位" in client.get(PERIODS).text


def test_blank_amount_field_falls_back_to_the_default(client, user, data):
    """按「清除」時下拉會送出空字串，不該變成錯誤。"""
    login(client)
    response = download(client, format="csv", amount_field="")
    assert response.status_code == 200
    assert "小計" in response.content.decode("utf-8")


def test_period_page_offers_the_amount_field_picker(client, user, data):
    login(client)
    page = client.get(PERIODS).text
    assert 'name="amount_field"' in page
    assert "MT扣帳" in page
    # 合約頁沒有出入金的概念，不該出現這個控制項
    assert 'name="amount_field"' not in client.get("/contracts").text


def test_unknown_export_format_is_refused(client, user, data):
    login(client)
    assert download_contracts(client, format="pdf").status_code == 303


def test_pages_offer_both_export_buttons(client, user, data):
    login(client)
    for path in ("/contracts", "/periods"):
        # 帶期間：不帶的話週表會停在本週，而 fixture 的快照不在那一週 ——
        # 那時是試算狀態，匯出鈕本來就不該出現
        page = client.get(path if path == "/contracts" else PERIODS).text
        assert "format=xlsx" in page and "format=csv" in page


def test_partial_returns_only_the_table_fragment(client, user, data):
    """即時篩選只換表格那一塊 —— 整頁重畫游標會跳掉。"""
    login(client)
    html = client.get("/contracts?partial=1").text
    assert "data-table" in html
    assert "<nav>" not in html and "<html" not in html


def test_filter_by_date_range(client, user, data):
    login(client)
    page = rows_of(client.get("/contracts?trade_date.from=2026-12-01").text)
    assert "22168" in page and "22501" not in page


def test_filter_by_amount_range_in_dollars(client, user, data):
    login(client)
    page = rows_of(client.get("/contracts?amount_usd.min=50000").text)
    assert "22168" in page and "22501" not in page


def test_filter_by_sell_account(client, user, data):
    login(client)
    page = rows_of(client.get("/contracts?sell_account=22502").text)
    assert "22501" in page and "22168" not in page


def test_filter_by_fx_rate_is_numeric(client, user, data):
    login(client)
    # 匯率存字串，字典序會把 "9" 排在 "32.19" 後面
    page = rows_of(client.get("/contracts?fx_rate.min=32").text)
    assert "22168" in page and "22501" not in page


def test_filter_by_bonus_day(client, user, data):
    login(client)
    page = rows_of(client.get("/contracts?bonus_day_of_month=14").text)
    assert "22501" in page and "22168" not in page


def test_bad_filter_value_is_shown_next_to_the_field(client, user, data):
    login(client)
    page = client.get("/contracts?amount_usd.min=abc&q=22168")
    # 壞條件不套用、其他條件照常生效，而且畫面要講出來
    assert "field-error" in page.text
    assert "22168" in page.text


def test_periods_filter_on_its_own_money_columns(client, user, data):
    login(client)
    page = rows_of(client.get(f"{PERIODS}&bonus.min=90000").text)
    assert "22168" in page and "22501" not in page


def test_filters_component_is_shared_by_both_pages(client, user, data):
    login(client)
    for path in ("/contracts", "/periods"):
        page = client.get(path).text
        assert "data-filters" in page
        assert "/static/filters.js" in page


# ─── 紅利日拆欄後的畫面（spec 2026-12-28 §4）──────────────────────────────

def test_contracts_page_renders_bonus_day_from_the_number(client, user, data):
    """號數存整數，畫面要還原成「每月 22 號」。

    這條是防模板漏改：Jinja2 讀不到的屬性會靜靜變成 Undefined 印成「—」，
    欄位改名之後整欄變空白也不會有人報錯。
    """
    login(client)
    page = client.get("/contracts")
    assert "每月 22 號" in page.text
    assert "每月 14 號" in page.text


def test_contracts_page_shows_status_instead_when_there_is_no_day(client, user, session, data):
    login(client)
    session.add(Contract(buy_account="50025", trade_date=date(2026, 12, 21),
                         client_name="客戶GD", amount_usd=-50_000_000_000,
                         bonus_day_of_month=None, bonus_status="出金", fx_rate="32.19"))
    session.commit()
    page = client.get("/contracts")
    assert "出金" in page.text


def test_contracts_page_shows_the_overridden_rate_and_keeps_the_original(client, user,
                                                                        session, data):
    """總表列 86：畫面顯示人工指定的 33.1，原文 HKD7.83651 留在 hint。"""
    login(client)
    session.add(Contract(buy_account="50034", trade_date=date(2026, 6, 12),
                         client_name="客戶ZZ6", amount_usd=25_000_000_000,
                         bonus_day_of_month=13, fx_rate="HKD7.83651",
                         override_fx_rate="33.1",
                         override_reason="US$375匯美元,依週領當日匯率"))
    session.commit()
    page = client.get("/contracts")
    assert "33.1" in page.text
    assert "HKD7.83651" in page.text


def test_contracts_page_shows_the_subtotal(client, user, session, data):
    """小計是總表最常看的數字，列表要有它（spec §4 的第 9 欄）。"""
    login(client)
    session.add(Contract(buy_account="50062", trade_date=date(2026, 12, 28),
                         client_name="客戶BA5", amount_usd=2_500_000_000,
                         bonus_day_of_month=29, fx_rate="33.08",
                         subtotal=4_010_950_000))
    session.commit()
    page = client.get("/contracts")
    assert "4010.95" in page.text


def test_contract_export_carries_every_column(client, user, session, data):
    """列表放不下的欄位要在匯出檔裡找得到 —— spec §4 說「要逐欄看就看匯出檔」。"""
    from app import table_columns as cols

    # 欄位定義搬到 app/table_columns.py 了（欄位顯示開關，2026-12-30）。
    # 問的是「全部欄位」，不是目前設定印出來的那些
    keys = {key for key, _ in cols.export_columns(cols.CONTRACT, hidden=())}
    assert {"bonus_day_of_month", "bonus_status", "rate_coefficient", "bonus_days",
            "receipt_note", "bonus", "bonus_3pct", "bonus_3pct_third", "entry_cost",
            "subtotal", "amount_twd", "doc_no", "remark",
            "override_fx_rate", "override_rate_coefficient", "override_reason"} <= keys


def test_contract_export_rows_fill_every_declared_column(client, user, session, data):
    """欄位清單與列的 key 不能各列一份 —— 漏一個就匯出一欄空白。"""
    from app import table_columns as cols
    from app.routes.data import _contract_rows

    rows = _contract_rows(session.query(Contract).all(), exported={})
    for key, _ in cols.export_columns(cols.CONTRACT, hidden=()):
        assert key in rows[0], key


# ─── 匯出檔上標註出過沒（2026-12-29）──────────────────────────────────────

def test_export_marks_every_sheet_as_not_yet_exported_the_first_time(client, user, data):
    import io

    import openpyxl

    login(client)
    wb = openpyxl.load_workbook(io.BytesIO(download_contracts(client, format="xlsx").content))
    assert wb.sheetnames == ["每月 14 號 non export", "每月 22 號 non export"]


def test_exporting_twice_marks_the_second_file_as_exported(client, user, data):
    """第二次出同一批，工作表要標 exported —— 那是重複的錢，不是新的。"""
    import io

    import openpyxl

    login(client)
    download_contracts(client, format="xlsx")          # 第一次
    wb = openpyxl.load_workbook(io.BytesIO(download_contracts(client, format="xlsx").content))
    assert wb.sheetnames == ["每月 14 號 exported", "每月 22 號 exported"]


def test_a_voided_export_puts_its_rows_back_to_not_exported(client, user, data, session):
    """作廢之後重出，要標回 non export —— 作廢的意思就是那一份不算數了。"""
    import io

    import openpyxl

    from app import exports
    from app.models import ExportRecord

    login(client)
    first = download_contracts(client, format="xlsx")
    file_name = first.headers["content-disposition"].split('filename="')[1].rstrip('"')
    record = session.scalar(select(ExportRecord).where(ExportRecord.file_name == file_name))
    exports.void(session, record, actor="robert", reason="測試")
    session.commit()

    wb = openpyxl.load_workbook(io.BytesIO(download_contracts(client, format="xlsx").content))
    assert wb.sheetnames == ["每月 14 號 non export", "每月 22 號 non export"]


# ─── 期間是一段區間，不是某一份快照（2026-12-29）────────────────────────

def test_a_span_picks_up_rows_from_every_snapshot_inside_it(client, user, data):
    """12/12～12/25 橫跨兩份快照，三列都要在。

    照快照的 period_start 比對的話，這一段會因為沒有一份快照剛好從 12/12
    開始而整張表空白 —— 日期選得到卻篩不出東西，比選不到更難理解。
    """
    login(client)
    page = client.get("/periods?period=2026-12-12&period_end=2026-12-25").text
    assert "22168" in page and "22501" in page
    assert "出自 2 份快照" in page


def test_a_span_that_cuts_through_a_snapshot_only_takes_the_days_in_it(client, user, data):
    """篩的是發放日，不是快照的頭尾 —— 只看 12/20～12/25 就只有 12/22 那一列。"""
    login(client)
    page = rows_of(client.get("/periods?period=2026-12-20&period_end=2026-12-25").text)
    assert "22168" in page
    assert "22501" not in page          # 它的發放日是 12-14


def test_a_row_that_cannot_be_converted_blocks_the_whole_file(client, user, data, session):
    """少發看得見，用錯幣別送出去看不見 —— 所以是擋整批，不是跳過那一列。"""
    from app.models import ExportRecord

    row = session.scalars(select(WeeklyPayout).order_by(WeeklyPayout.id)).first()
    row.used_fx_rate = ""               # 換不回美元
    session.commit()

    login(client)
    response = download(client, format="csv", amount_field="subtotal")
    assert response.status_code == 303          # 沒產檔，退回週表
    assert session.scalars(select(ExportRecord)).all() == []
    assert "換不回美元" in client.get(PERIODS).text


def test_the_span_includes_both_ends(client, user, data):
    """起訖同一天要撈得到那一天 —— 區間含端點。"""
    login(client)
    page = client.get("/periods?period=2026-12-14&period_end=2026-12-14").text
    assert "22501" in page              # 12-14 那兩列
    assert "2026-12-22" not in page     # 12-22 那一列不在範圍內


# ─── 匯出檔裡要寫得出是哪一次（2026-12-29）────────────────────────────────

def _sheet(response, name):
    import io

    import openpyxl

    return openpyxl.load_workbook(io.BytesIO(response.content))[name]


def _header_index(ws, label):
    return [c.value for c in ws[1]].index(label) + 1


def test_a_row_that_never_went_out_has_no_export_stamp(client, user, data):
    login(client)
    ws = _sheet(download_contracts(client, format="xlsx"), "每月 22 號 non export")
    code = _header_index(ws, "匯出編號")
    name = _header_index(ws, "匯出檔名")
    assert ws.cell(row=2, column=code).value is None
    assert ws.cell(row=2, column=name).value is None


def test_the_second_file_says_which_export_the_row_came_from(client, user, data, session):
    """工作表標 exported 只說「出過」，這兩欄說「出在哪一份」——

    拿著手上那個檔回頭查是哪一批時靠它。
    """
    from app.models import ExportRecord

    login(client)
    first = download_contracts(client, format="xlsx")
    first_name = first.headers["content-disposition"].split('filename="')[1].rstrip('"')
    first_code = session.scalar(
        select(ExportRecord.code).where(ExportRecord.file_name == first_name)
    )

    ws = _sheet(download_contracts(client, format="xlsx"), "每月 22 號 exported")
    # 兩欄並存是刻意的：編號 join 得回 /exports 那一筆（筆數、總額、確認了沒），
    # 檔名是人手上真正拿到的那個檔。與 models.py 上那兩欄同一套語意。
    assert ws.cell(row=2, column=_header_index(ws, "匯出編號")).value == first_code
    assert ws.cell(row=2, column=_header_index(ws, "匯出檔名")).value == first_name


def test_a_voided_export_leaves_no_stamp(client, user, data, session):
    """作廢的那一份不算數，標註與編號都要跟著消失 —— 兩邊講的要是同一件事。"""
    from app import exports
    from app.models import ExportRecord

    login(client)
    first = download_contracts(client, format="xlsx")
    file_name = first.headers["content-disposition"].split('filename="')[1].rstrip('"')
    exports.void(session,
                 session.scalar(select(ExportRecord).where(
                     ExportRecord.file_name == file_name)),
                 actor="robert", reason="測試")
    session.commit()

    ws = _sheet(download_contracts(client, format="xlsx"), "每月 22 號 non export")
    assert ws.cell(row=2, column=_header_index(ws, "匯出編號")).value is None


def test_csv_carries_the_export_stamp_too():
    from app import table_columns as cols

    columns = cols.export_columns(cols.CONTRACT, hidden=())
    assert ("export_code", "匯出編號") in columns
    assert ("export_file_name", "匯出檔名") in columns


# ─── 沒快照的期間從總表現算（2026-12-29）──────────────────────────────────

ESTIMATE_SPAN = "period=2027-01-17&period_end=2027-01-23"


@pytest.fixture
def payable(session, data):
    """讓 fixture 的合約算得出紅利。

    data 裡的合約只有金額與匯率，沒有係數與天數 —— 週表規則會把它們擋下來
    （「係數不是數字；天數是空的」）。那是對的行為，但要測「現算看得到」就
    得先有一張算得出來的合約。
    """
    for c in session.scalars(select(Contract)).all():
        c.rate_coefficient = "20"
        c.bonus_days = 30
    session.commit()


def test_a_period_without_a_snapshot_still_shows_the_contracts(client, user, payable):
    """總表有紅利日 22 號，選到 22 號那一天就要看得到 —— 不能因為還沒按過
    「產生週表」就給一片空白。資料本來就在資料庫的 contract 表裡。
    """
    login(client)
    page = client.get(f"/periods?{ESTIMATE_SPAN}").text
    assert "22168" in page              # 紅利日 22 號那張合約
    assert "這段期間還沒有產生過快照，或目前的篩選條件下沒有資料" not in page


def test_an_estimate_says_it_is_an_estimate(client, user, payable):
    login(client)
    assert "試算" in client.get(f"/periods?{ESTIMATE_SPAN}").text


def test_a_snapshot_period_is_not_recomputed(client, user, payable):
    """已經產生過的期間照舊讀快照 —— 那是已經發出去的錢，不跟著總表變動。"""
    login(client)
    page = client.get("/periods?period=2026-12-19&period_end=2026-12-25").text
    assert "試算" not in page


def test_filters_work_on_an_estimate_too(client, user, payable):
    """試算狀態下篩選不能失效，否則就是下一個「為什麼篩了沒反應」。"""
    login(client)
    assert "22168" in rows_of(client.get(f"/periods?{ESTIMATE_SPAN}&q=22168").text)
    assert "22168" not in rows_of(client.get(f"/periods?{ESTIMATE_SPAN}&q=22501").text)


def test_narrowing_the_span_works_on_an_estimate_too(client, user, payable):
    """試算狀態下換一段日期也要跟著變 —— 現算的那一段就是畫面上選的那一段。"""
    login(client)
    assert "22168" in rows_of(client.get(
        "/periods?period=2027-01-22&period_end=2027-01-23").text)
    assert "22168" not in rows_of(client.get(
        "/periods?period=2027-01-17&period_end=2027-01-18").text)


def test_exporting_an_estimate_finalises_it_first(client, user, payable, session):
    """試算的期間按匯出 —— 先定案再產檔，一個動作。

    這條原本是「試算不給匯出」。定案與匯出合併之後（2026-12-29），擋下來反而
    是錯的：那會讓人卡在一個沒有按鈕可以解的狀態。
    """
    from app.models import WeeklyReport

    login(client)
    # data fixture 本來就有兩份快照（別的期間），所以比增量不比總數
    before = session.scalar(select(func.count()).select_from(WeeklyReport))

    client.get(f"/periods/export?{ESTIMATE_SPAN}&format=csv")
    response = client.post(f"/periods/export?{ESTIMATE_SPAN}", data={"format": "csv"},
                           follow_redirects=False)

    assert response.status_code == 200, "應該直接拿到檔案"
    session.expire_all()
    after = session.scalar(select(func.count()).select_from(WeeklyReport))
    assert after == before + 1, "這一期要被定案成一份新的快照"


def test_an_estimate_writes_nothing(client, user, payable, session):
    """開個頁面不該產生快照 —— 快照是「已發放的錢」的憑據。"""
    from sqlalchemy import func

    from app.models import WeeklyReport

    before = session.scalar(select(func.count()).select_from(WeeklyReport))
    login(client)
    client.get(f"/periods?{ESTIMATE_SPAN}")
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(WeeklyReport)) == before


def test_no_row_is_dated_outside_the_chosen_period(client, user, payable):
    """**發放日那一欄只會出現期間內的日期。** 業績列也一樣。

    一度讓業績列放入金日（想對照總表 A 欄），結果每一筆都掉到期間之前 ——
    「12/05～12/11 這一期怎麼會有 12/04」。入金日在「進場日期」那一欄本來
    就看得到。
    """
    login(client)
    for span, (lo, hi) in {
        "period=2026-12-05&period_end=2026-12-11": ("2026-12-05", "2026-12-11"),
        "period=2026-12-26&period_end=2027-01-01": ("2026-12-26", "2027-01-01"),
        ESTIMATE_SPAN: ("2027-01-17", "2027-01-23"),
    }.items():
        dates = _dates_in_order(client.get(f"/periods?{span}").text)
        outside = [d for d in dates if not (lo <= d <= hi)]
        assert not outside, f"{span} 出現期間外的發放日：{outside}"


def test_a_bonus_row_is_still_cut_by_the_day(client, user, data):
    """紅利列照舊按發放日切 —— 它那個日期是真的發放日。"""
    login(client)
    page = rows_of(client.get("/periods?period=2026-12-20&period_end=2026-12-25").text)
    assert "22168" in page
    assert "22501" not in page          # 它的發放日是 12-14


def _dates_in_order(page_text):
    """每一列的第一欄（發放日）。第二欄是進場日期，不能一起抓。"""
    import re

    return re.findall(r"<tr>\s*<td>(\d{4}-\d{2}-\d{2})", page_text)


def test_the_bonus_block_comes_before_the_perf3_block(client, user, session, payable):
    """照 Eda 的週報表排：紅利區在上、業績3% 區在下。

    業績列的發放日刻意比紅利列早（01-18 vs 01-22）—— 純按日期排的話它會跑到
    最前面，只有分區排序才會把它壓到最後。
    """
    # 進場 2027-01-11 → 滿 7 天是 01-18，落在 ESTIMATE_SPAN 這一期的業績區
    session.add(Contract(
        buy_account="50034", sell_account="50035", client_name="客戶ZZ6",
        trade_date=date(2027, 1, 11), amount_usd=50_000_000_000,
        bonus_day_of_month=5, fx_rate="32.955", rate_coefficient="20", bonus_days=30,
    ))
    session.commit()

    login(client)
    dates = _dates_in_order(client.get(f"/periods?{ESTIMATE_SPAN}").text)
    assert "2027-01-18" in dates, "這組資料應該算得出業績列"
    assert "2027-01-22" in dates, "這組資料應該算得出紅利列"
    assert dates.index("2027-01-22") < dates.index("2027-01-18"), (
        f"業績列沒有排在紅利區後面：{dates}"
    )


def test_an_estimate_is_sorted_the_same_way(client, user, payable):
    """試算路徑的順序要跟快照路徑一致 —— 不然同一個畫面換個狀態就重排。"""
    login(client)
    page = client.get(f"/periods?{ESTIMATE_SPAN}").text
    dates = _dates_in_order(page)
    assert dates, "抓不到任何日期，選擇器壞了"
    assert dates == sorted(dates), f"試算列沒有依日期排序：{dates[:6]}"


# ─── 預設期間跟著日曆走（2026-12-29）──────────────────────────────────────

def test_the_default_period_is_the_current_week_not_the_last_snapshot(
    client, user, data, monkeypatch
):
    """不帶期間時顯示**本期**，不是最近產生過的那一期。

    舊行為是「最近產生過的那一期」，所以日曆往前走了它不動 —— 下禮拜打開還是
    停在上次產生的期間，看的人會以為那就是最新的一期。
    """
    import app.routes.data as data_routes

    # 2027-01-20 是週三，它所在的一期是 01-16（六）～01-22（五）
    monkeypatch.setattr(data_routes, "utcnow",
                        lambda: datetime(2027, 1, 20, 9, 0, tzinfo=timezone.utc))

    login(client)
    page = client.get("/periods").text
    assert "2027-01-16" in page and "2027-01-22" in page
    # fixture 裡最近產生過的是 12/19～12/25，不該再出現在日期框裡
    assert 'value="2026-12-19"' not in page


def test_the_default_period_moves_with_the_calendar(client, user, data, monkeypatch):
    """隔一週再打開，預設就往前一期 —— 這是跟舊行為最大的差別。"""
    import app.routes.data as data_routes

    seen = []
    for day, expected_start in [(date(2027, 1, 20), "2027-01-16"),
                                (date(2027, 1, 27), "2027-01-23")]:
        monkeypatch.setattr(
            data_routes, "utcnow",
            lambda day=day: datetime(day.year, day.month, day.day, 9, 0, tzinfo=timezone.utc),
        )
        login(client)
        page = client.get("/periods").text
        seen.append(expected_start in page)
    assert all(seen), "預設期間沒有跟著日曆往前"


def test_an_explicit_period_still_wins(client, user, data):
    """網址帶了期間就照帶的用，預設不插手。"""
    login(client)
    page = client.get("/periods?period=2026-12-19&period_end=2026-12-25").text
    assert 'value="2026-12-19"' in page


# ─── 期間要跟著篩選列一起走（2026-12-29）────────────────────────────────────

def test_clicking_the_export_button_exports_the_period_on_screen(client, user, data):
    """照畫面上那顆按鈕的連結送出，匯到的要是畫面上那一段。

    期間的輸入框在 _period_picker.html，那是跟篩選列不同的一張 form —— 沒把
    期間塞進篩選列的話，連結只剩 `?format=csv`，按下去就照預設（本期）去算：
    輕則被「還沒產生過快照」擋下來，等本期也有了快照就會匯出另一週的列並蓋上
    匯出章 —— 而那是要上傳 CRM 的錢。
    """
    import html as html_lib
    import re

    login(client)
    page = client.get("/periods?period=2026-12-19&period_end=2026-12-25").text
    href = html_lib.unescape(
        re.search(r'href="(/periods/export[^"]*format=csv)"', page).group(1)
    )
    assert "period=2026-12-19" in href and "period_end=2026-12-25" in href

    query = href.split("?", 1)[1]
    client.get(f"/periods/export?{query}")
    got = client.post(f"/periods/export?{query}", data={"format": "csv"},
                      follow_redirects=False)
    assert got.status_code == 200, "被擋掉了 —— 連結帶的不是畫面上那一段"
    body = got.content.decode("utf-8-sig")
    # 12/19～12/25 那一份快照只有 22168 這張合約
    assert "22168" in body and "22501" not in body


def test_the_partial_carries_the_period_heading_too(client, user, data):
    """即時重畫換掉的那一塊要包含「這是哪一段」。

    期間變成篩選列的控制項之後，改日期走的是即時重畫（只換 partial 回傳的
    東西）。標題與「出自 N 份快照」留在整頁模板的話，表格換成新的一段了，
    上面還寫著舊的那一段 —— 而那兩個數字正是用來核對自己在看哪一段的。
    """
    login(client)
    html = client.get("/periods?period=2026-12-12&period_end=2026-12-18&partial=1").text
    assert "<nav>" not in html, "partial 不該是整頁"
    assert "2026-12-12 ～ 2026-12-18" in html
    assert "份快照" in html


def test_the_period_is_the_only_date_control_on_the_weekly_page(client, user, data):
    """週表上的日期只剩一組，而且就在篩選列裡。

    原本上面是期間（另一張 form，按「看這一段」才送出），下面篩選列又有一個
    「發放日」區間 —— 兩個問的是同一件事。合併成一個之後，選完就即時重畫，
    不必再按按鈕。
    """
    login(client)
    body = client.get("/periods?period=2026-12-19&period_end=2026-12-25").text
    assert 'action="/periods"' not in body, "期間那張 form 要收進篩選列"
    assert 'name="payout_date.from"' not in body, "發放日區間要跟期間合併掉"
    assert 'type="date" name="period" value="2026-12-19"' in body
    assert 'type="date" name="period_end" value="2026-12-25"' in body


# ─── 分頁（2026-12-30）──────────────────────────────────────────────────

# 這 35 列全在這一段裡，而且這一段有快照 —— 走的是 SQL 分頁那條路
MANY_SPAN = "period=2027-02-06&period_end=2027-02-12"
# 同一批合約的紅利日是 10 號，這一段沒有快照 —— 走的是現算那條路
ESTIMATE_MANY_SPAN = "period=2027-03-06&period_end=2027-03-12"


@pytest.fixture
def many(session):
    """35 張合約、35 列發放 —— 比預設的一頁 30 列多五列。

    多出來的五列才是重點：第一頁畫不到它們，而合計、列數、頁碼都得講得出
    它們還在。兩區的列數刻意不一樣（紅利 20、業績3% 15），合計才分得出是
    哪一區算錯。
    """
    report = WeeklyReport(period_start=date(2027, 2, 6), period_end=date(2027, 2, 12),
                          rule_version="v1", generated_by="robert", line_count=35,
                          subtotal_twd=5_000_000_000)
    session.add(report)
    session.flush()
    for i in range(35):
        # 進場日各自不同：總表按它倒序排，同一天的話分頁切在哪裡就不固定
        contract = Contract(
            buy_account=f"9{i:04d}", trade_date=date(2027, 1, 1) - timedelta(days=i),
            client_name=f"客{i:02d}", amount_usd=100_000_000_000,
            bonus_day_of_month=10, fx_rate="32.00", rate_coefficient="20", bonus_days=30,
        )
        session.add(contract)
        session.flush()
        bonus = i < 20
        session.add(WeeklyPayout(
            contract_id=contract.id, report_id=report.id,
            period_start=report.period_start, period_end=report.period_end,
            section="bonus" if bonus else "perf3",
            payout_date=date(2027, 2, 9),
            subtotal=100_000_000 if bonus else 200_000_000,
            used_fx_rate="32.00", used_rate_coefficient="20",
        ))
    session.commit()


def test_a_long_list_is_paged_at_thirty_rows(client, user, many):
    login(client)
    page = client.get("/contracts").text
    assert "共 35 列 · 第 1 / 2 頁" in page
    assert "90029" in rows_of(page) and "90030" not in rows_of(page)


def test_the_pager_offers_every_page_in_a_dropdown(client, user, many):
    """上一頁／下一頁只走得到隔壁 —— 要跳到第 7 頁得按六次。

    下拉一次列出全部頁碼，選了就直接過去，目前這一頁是選起來的那個。
    """
    login(client)
    page = client.get("/contracts").text
    assert '<select data-page-jump>' in page
    assert '<option value="1" selected>1</option>' in page
    assert '<option value="2">2</option>' in page
    assert '<option value="3">' not in page          # 只有兩頁


def test_the_dropdown_marks_the_page_you_are_on(client, user, many):
    login(client)
    page = client.get("/contracts?page=2").text
    assert '<option value="2" selected>2</option>' in page
    assert '<option value="1">1</option>' in page


def test_one_page_needs_no_dropdown(client, user, many):
    """只有一頁時不畫下拉（列數那行照留）—— 永遠只有一個選項的下拉只是雜訊。"""
    login(client)
    page = client.get("/contracts?per_page=50").text
    assert "data-page-jump" not in page


def test_the_second_page_carries_the_rest(client, user, many):
    login(client)
    page = client.get("/contracts?page=2").text
    assert "第 2 / 2 頁" in page
    assert "90030" in rows_of(page) and "90034" in rows_of(page)
    assert "90029" not in rows_of(page)


def test_the_page_size_can_be_changed(client, user, many):
    login(client)
    page = client.get("/contracts?per_page=50").text
    assert "共 35 列 · 第 1 / 1 頁" in page
    assert "90034" in page


def test_a_page_size_that_is_not_offered_falls_back_to_the_default(client, user, many):
    """放行任意數字等於留一個把分頁繞過去的後門（per_page=100000）。"""
    login(client)
    for bad in ("100000", "0", "-1", "abc"):
        page = client.get(f"/contracts?per_page={bad}").text
        assert "第 1 / 2 頁" in page, bad
        assert "90030" not in rows_of(page), bad


def test_a_page_past_the_end_lands_on_the_last_one(client, user, many):
    """停在超出去的那一頁只會看到空白，而看的人分不出是網址壞了還是資料沒了。"""
    login(client)
    page = client.get("/contracts?page=99").text
    assert "第 2 / 2 頁" in page
    assert "90034" in page


def test_a_page_that_is_not_a_number_lands_on_the_first(client, user, many):
    login(client)
    assert "第 1 / 2 頁" in client.get("/contracts?page=abc").text


def test_paging_keeps_the_filter(client, user, many):
    """換頁連結要帶著目前的條件，否則翻到第二頁就變成沒篩過的全部。"""
    login(client)
    page = client.get("/contracts?q=客").text
    assert 'href="/contracts?q=%E5%AE%A2&amp;page=2"' in page


def test_the_weekly_page_is_paged_too(client, user, many):
    login(client)
    page = client.get(f"/periods?{MANY_SPAN}").text
    assert "共 35 列 · 第 1 / 2 頁" in page
    assert "90030" not in rows_of(page)


def test_the_weekly_totals_do_not_move_with_the_page(client, user, many):
    """合計問的是整段，不是畫面上這 30 列。

    把本頁加一加當成「這一期要發多少錢」，對帳的人會拿它去比 Eda 的合計，
    然後以為系統少算了錢 —— 少掉的其實在第二頁。
    """
    login(client)
    for page in (client.get(f"/periods?{MANY_SPAN}").text,
                 client.get(f"/periods?{MANY_SPAN}&page=2").text):
        assert "35 列，紅利合計 NT$ 2000" in page
        assert "業績3% NT$ 3000" in page
        assert "總計 NT$ 5000" in page


def test_each_section_counts_the_whole_span_not_the_page(client, user, many):
    """兩區的標題寫的是整段各有幾列 —— 跟它旁邊那個合計同一個口徑。"""
    login(client)
    page = client.get(f"/periods?{MANY_SPAN}").text
    assert "紅利 <span class=\"hint\">20 列" in page
    assert "業績 3% <span class=\"hint\">15 列" in page


def test_showing_one_section_pages_only_that_section(client, user, many):
    """選了「只看紅利」就照紅利那 20 列分頁。

    先切完整段再挑一區的話，第二頁全是業績列 —— 選紅利的人會翻到一頁空白。
    """
    login(client)
    page = client.get(f"/periods?{MANY_SPAN}&show=bonus").text
    assert "共 20 列 · 第 1 / 1 頁" in page
    assert "90019" in rows_of(page)
    assert "90020" not in rows_of(page)          # 業績區的第一列
    # 合計仍然含兩區，而且畫面上要講出來
    assert "總計 NT$ 5000" in page
    assert "另一區只是沒印出來" in page


def test_an_estimate_is_paged_too(client, user, many):
    """現算那條路不走 SQL，分頁是在 Python 切的 —— 合計一樣不跟著頁碼走。"""
    login(client)
    first = client.get(f"/periods?{ESTIMATE_MANY_SPAN}").text
    second = client.get(f"/periods?{ESTIMATE_MANY_SPAN}&page=2").text
    assert "試算" in first
    assert "共 35 列 · 第 1 / 2 頁" in first
    assert "共 35 列 · 第 2 / 2 頁" in second
    assert "90000" in rows_of(first) and "90000" not in rows_of(second)


def test_export_is_not_paged(client, user, many):
    """匯出的目的就是把全部帶走 —— 畫面停在第 2 頁不該讓檔案只剩五列。"""
    login(client)
    text = download_contracts(
        client, format="csv", page="2", per_page="30").content.decode("utf-8-sig")
    assert "90000" in text and "90034" in text


def test_paging_is_not_recorded_as_a_filter(client, user, many, session):
    """留痕記的是「匯出了哪一批」。page 進去會讓人以為那一批只匯了一頁。"""
    from app.models import AuditLog

    login(client)
    download_contracts(client, format="csv", page="2", per_page="30")
    entry = session.scalars(
        select(AuditLog).order_by(AuditLog.id.desc())
    ).first()
    assert "page" not in str(entry.detail)



def test_the_empty_client_list_spans_exactly_the_columns_on_screen(client, make_user):
    """「操作」欄只有改得動的人看得到，空列的 colspan 要跟著少一格。

    多撐一格的話，空名單那行字會被推出表格邊界 —— 而那正是第一次打開這一頁
    會看到的畫面。
    """
    make_user("wendy", role="viewer")
    login(client, "wendy")

    page = client.get("/clients").text
    head = page.split("<thead>")[1].split("</thead>")[0]
    body = page.split("<tbody>")[1].split("</tbody>")[0]

    assert "名單還是空的" in body
    assert int(body.split('colspan="')[1].split('"')[0]) == head.count("<th")


# ---------------------------------------------------- 欄位顯示開關（全站共用）
#
# 設定本身的讀寫與權限在 tests/test_column_settings.py；這裡測的是它對這兩張
# 畫面與匯出檔的實際影響。


def hide(session, table, *keys):
    """直接寫設定，不走設定頁 —— 這裡測的是結果，不是那張表單。"""
    from app import table_columns as cols

    cols.save_hidden(session, table, set(keys), actor="robert")
    session.commit()


def test_hidden_column_disappears_from_the_contracts_page(client, user, data, session):
    from app import table_columns as cols

    login(client)
    assert "小計" in client.get("/contracts").text
    hide(session, cols.CONTRACT, "subtotal", *cols.default_hidden(cols.CONTRACT))
    assert "小計" not in client.get("/contracts").text
    # 藏的是欄位不是列 —— 合約本身照樣在
    assert "22168" in client.get("/contracts").text


def test_hidden_column_disappears_from_the_contracts_export(client, user, data, session):
    """畫面與匯出吃同一份設定，不會有「畫面看不到、檔案裡還在」。"""
    from app import table_columns as cols

    login(client)
    hide(session, cols.CONTRACT, "subtotal", *cols.default_hidden(cols.CONTRACT))
    text = download_contracts(client, format="csv").content.decode("utf-8-sig")
    assert "小計" not in text.splitlines()[0]
    assert "買入帳號" in text.splitlines()[0]


def test_hiding_the_fx_column_takes_the_coefficient_with_it(client, user, data, session):
    """畫面一格、匯出兩欄的那種：藏了匯率，係數不能自己留在檔案裡。"""
    from app import table_columns as cols

    login(client)
    hide(session, cols.CONTRACT, "fx_rate", *cols.default_hidden(cols.CONTRACT))
    header = download_contracts(client, format="csv").content.decode("utf-8-sig").splitlines()[0]
    names = header.split(",")
    assert "匯率" not in names and "係數" not in names
    # 「人工指定匯率」是另一個欄位（匯出限定），有自己的開關，不被連坐
    assert "人工指定匯率" in names


def test_turning_on_a_default_hidden_column_puts_it_on_the_page(client, user, data, session):
    """紅利預設不印，打開就要出現 —— 總表的合計要靠它。"""
    from app import table_columns as cols

    login(client)
    hidden = set(cols.default_hidden(cols.CONTRACT)) - {"bonus"}
    hide(session, cols.CONTRACT, *hidden)
    assert ">紅利<" in client.get("/contracts").text


def test_hidden_column_disappears_from_the_weekly_page(client, user, data, session):
    from app import table_columns as cols

    login(client)
    header = '<th class="num">MT扣帳(US$)</th>'
    assert header in client.get(PERIODS).text
    hide(session, cols.WEEKLY_BONUS, "mt_debit")
    body = client.get(PERIODS).text
    assert header not in body
    # 藏的是欄位不是列 —— 這一段的發放照樣在
    assert "22168" in body
    # 篩選列那個同名的區間輸入留著：那是「要篩哪些列」，與印不印無關
    assert "<label>MT扣帳(US$)</label>" in body


def test_the_weekly_crm_file_keeps_its_seven_columns_whatever_is_hidden(
    client, user, data, session
):
    """CRM 範本的欄位不增不減，欄位開關碰不到它。"""
    from app import table_columns as cols

    login(client)
    hide(session, cols.WEEKLY_BONUS, "mt_debit", "subtotal", "bonus")
    lines = download(client, format="csv").content.decode("utf-8").splitlines()
    assert lines[0] == "direction,target,user_email,account_number,amount,principal_channel,note"


# ─── 週表匯出跟著畫面上的「顯示」（2026-12-30 改）────────────────────────
#
# 在這之前不管畫面選哪一區，匯出一律兩區都出。改成跟著畫面之後，選了「只看
# 紅利」按匯出就只出紅利列 —— 所以確認頁要寫出這次出的是哪一區。


@pytest.fixture
def perf3_row(session, data):
    """在 data 的基礎上補一列業績3%，才有兩區可以分。"""
    # 一張合約在同一期只能有一列（唯一約束是 contract_id + period_start），
    # 所以挑 12/19 那一期還沒有列的 22501
    contract = session.scalars(select(Contract).where(Contract.buy_account == "22501")).one()
    report = session.scalars(
        select(WeeklyReport).where(WeeklyReport.period_start == date(2026, 12, 19))
    ).one()
    session.add(WeeklyPayout(
        contract_id=contract.id, report_id=report.id,
        period_start=date(2026, 12, 19), period_end=date(2026, 12, 25),
        section="perf3", payout_date=date(2026, 12, 22),
        bonus_3pct=9_000_000_000, subtotal=9_000_000_000,
        used_fx_rate="31.74",
    ))
    session.commit()


def test_weekly_export_covers_both_sections_when_showing_everything(client, user, perf3_row):
    """沒選區域（＝畫面上兩區都印）時，檔裡就是兩區：紅利 3 列 ＋ 業績 1 列。"""
    login(client)
    lines = download(client, format="csv").content.decode("utf-8").splitlines()
    assert len(lines) == 5  # 表頭 + 4 列


def test_weekly_export_only_covers_the_section_on_screen(client, user, perf3_row):
    """選了只看紅利，出的檔就只有紅利列。

    金額欄固定小計（兩區都有值），所以差別只會來自區域本身。
    """
    login(client)
    lines = download(client, format="csv", show="bonus").content.decode("utf-8").splitlines()
    assert len(lines) == 4  # 表頭 + 紅利那 3 列，業績那一列沒出
    assert all(",22501," not in line or "2026-12-12" in line for line in lines[1:])


def test_weekly_export_audit_records_which_section_went_out(client, user, perf3_row, session):
    """show 會改變檔裡有哪些錢，所以它要留在稽核的條件裡。"""
    from app.models import AuditLog

    login(client)
    download(client, format="csv", show="bonus")
    entry = session.scalars(
        select(AuditLog).where(AuditLog.action == "export.create").order_by(AuditLog.id.desc())
    ).first()
    assert entry.detail["filters"]["show"] == "bonus"


def test_the_confirm_page_says_which_section_is_going_out(client, user, perf3_row):
    """少掉一半的錢在 CSV 上看不出來，按下確認之前要看得出來。"""
    login(client)
    page = client.get(f"/periods/export?{urlencode({**SPAN, 'show': 'bonus'})}").text
    assert "只出這一區" in page
    assert "全部（兩區都出）" in client.get(f"/periods/export?{urlencode(SPAN)}").text


# ─── 總和（2026-12-30）──────────────────────────────────────────────────
#
# 合計一律另外問一次整個篩選結果，跟頁碼無關：把畫面上這一頁加一加當成總數，
# 對帳的人會拿它去比 Eda 的合計，然後以為系統少算了錢 —— 少掉的其實在第二頁。


def total_row(body: str) -> str:
    """表格底下那一列合計。"""
    start = body.index("<tfoot")
    return body[start:body.index("</tfoot>", start)]


def test_contracts_table_has_a_total_row(client, user, data):
    login(client)
    row = total_row(client.get("/contracts").text)
    assert "合計" in row
    # 100000.00 + 20000.00
    assert "120000.00" in row


def test_the_contract_total_covers_every_page_not_just_this_one(client, user, data):
    """分頁之後合計不變 —— 它問的是整個篩選結果。"""
    login(client)
    assert "120000.00" in total_row(client.get("/contracts?per_page=30").text)
    one = client.get("/contracts?per_page=30&page=1").text
    assert one.count("22168") >= 1
    assert "120000.00" in total_row(one)


def test_the_contract_total_follows_the_filter(client, user, data):
    login(client)
    row = total_row(client.get("/contracts?q=22501").text)
    assert "20000.00" in row and "120000.00" not in row


def test_turning_on_the_bonus_column_adds_its_total(client, user, data, session):
    """紅利預設不印；打開之後合計列要跟著多一格。"""
    from app import table_columns as cols

    login(client)
    contract = session.scalars(select(Contract).where(Contract.buy_account == "22168")).one()
    contract.bonus = 5_000_000_000
    hide(session, cols.CONTRACT, *(set(cols.default_hidden(cols.CONTRACT)) - {"bonus"}))
    assert "5000.00" in total_row(client.get("/contracts").text)


def test_an_all_empty_money_column_totals_to_a_dash(client, user, data):
    """一列都沒有值的欄位合計是「—」，不是 0 —— 0 看起來像真的算出來是零。"""
    login(client)
    assert "—" in total_row(client.get("/contracts").text)


def test_the_total_row_skips_hidden_columns(client, user, data, session):
    """合計列與表頭跑同一份欄位，格數一定對得齊。"""
    from app import table_columns as cols

    login(client)
    hide(session, cols.CONTRACT, "amount_usd", *cols.default_hidden(cols.CONTRACT))
    body = client.get("/contracts").text
    assert "120000.00" not in total_row(body)
    import re
    headers = re.findall(r"<th[ >]", body[:body.index("<tfoot")])
    assert len(headers) == total_row(body).count("<td")


def test_weekly_sections_each_get_their_own_total(client, user, data):
    """紅利區的合計要跟上面那句文字摘要對得起來。"""
    login(client)
    body = client.get(PERIODS).text
    # 三列紅利：65910 + 13144 + 65000
    assert "144054" in body.split("<tfoot")[1]


def test_the_weekly_total_covers_every_page(client, user, data):
    login(client)
    body = client.get(f"{PERIODS}&per_page=30&page=1").text
    assert "144054" in body.split("<tfoot")[1]


# ── 「帳號或姓名」從現有值選 ─────────────────────────────────────────
def test_keyword_filter_offers_the_values_that_exist(client, user, data):
    """打字猜不到的值就篩不到東西，而畫面只會變成空的一片。

    所以這一格要把資料庫裡真的有的帳號與姓名列出來讓人挑 —— 挑得到的每一個
    一定篩得出列。
    """
    login(client)
    body = client.get("/contracts").text

    assert '<datalist id="opt-q">' in body
    for value in ("22168", "22501", "素", "憶3"):
        assert f'<option value="{value}">' in body


def test_keyword_suggestions_are_on_the_weekly_page_too(client, user, data):
    """同一個篩選欄位兩頁共用（_SHARED_FILTERS），選項不該只有一邊有。"""
    login(client)
    body = client.get("/periods").text

    assert '<datalist id="opt-q">' in body
    assert '<option value="22168">' in body


def test_keyword_is_still_free_text(client, user, data):
    """選單只是提示：打一半的字照樣篩得到，不要逼人只能選整個值。"""
    login(client)
    rows = rows_of(client.get("/contracts?q=221").text)

    assert "22168" in rows and "憶3" not in rows


# ─── 非美元金額在總表上的樣子（總表的 'HK30'）────────────────────────

def test_contracts_page_shows_a_foreign_amount_verbatim(client, user, session, data):
    """金額那一格不是美元時，畫面要印原文並說它還沒定價 —— 印「—」的話，
    看起來像 Eda 漏填，沒有人會去指定金額。"""
    session.add(Contract(buy_account="22999", trade_date=date(2026, 12, 23),
                         client_name="港", amount_usd=None, amount_raw="HK30"))
    session.commit()
    login(client)
    body = client.get("/contracts").text
    assert "HK30" in body
    assert "未指定美元金額" in body


def test_contracts_page_shows_the_overridden_amount(client, user, session, data):
    session.add(Contract(buy_account="22998", trade_date=date(2026, 12, 24),
                         client_name="港2", amount_usd=None, amount_raw="HK30",
                         override_amount_usd=300_000_000))
    session.commit()
    login(client)
    body = client.get("/contracts").text
    assert "300.00" in body
    assert "檔案原文 HK30" in body


def test_contract_totals_include_the_overridden_amount(client, user, session, data):
    """畫面合計與統計頁用同一條規則 —— 兩邊差一筆的話，對帳的人會以為錢不見了。"""
    session.add(Contract(buy_account="22997", trade_date=date(2026, 12, 25),
                         client_name="港3", amount_usd=None, amount_raw="HK30",
                         override_amount_usd=300_000_000))
    session.commit()
    login(client)
    body = client.get("/contracts").text
    # 既有兩列 100,000 + 20,000，加上人工指定的 300
    assert "120300.00" in body


def test_export_carries_the_raw_amount(client, user, session, data):
    """匯出檔要帶得出原文與人工指定的金額，拿去對帳的人才知道那列是怎麼回事。"""
    import io

    import openpyxl

    session.add(Contract(buy_account="22996", trade_date=date(2026, 12, 26),
                         client_name="港4", bonus_day_of_month=22,
                         amount_usd=None, amount_raw="HK30",
                         override_amount_usd=300_000_000))
    session.commit()
    login(client)
    response = download_contracts(client, format="xlsx")

    wb = openpyxl.load_workbook(io.BytesIO(response.content))
    cells = [c.value for sheet in wb.worksheets for row in sheet.iter_rows() for c in row]
    assert "HK30" in cells
    assert 300.0 in cells


# ── 週表「表格原樣匯出」────────────────────────────────────────────────
#
# 與 /periods/export（CRM 批次出入金）是兩個不同的東西：這一份是給人核對的
# 報表，欄位跟畫面同一份、幣別照畫面原樣、而且**不蓋「已匯出」章**。

def download_weekly_table(client, **params):
    """兩段式匯出：先看確認頁，再按確認。與 download() 同一套流程。"""
    query = urlencode({**SPAN, **params})
    client.get(f"/periods/table-export?{query}")
    return client.post(f"/periods/table-export?{query}", data=params,
                       follow_redirects=False)


def test_the_weekly_table_export_keeps_twd_as_twd(client, user, data):
    """小計在快照上是台幣，這份報表照原樣出 —— 不像 CRM 檔那樣換回美元。

    fixture 的小計是 65910 元台幣、匯率 32.19。換匯的話會變成 2047.53，
    那正是這份檔與 CRM 檔最容易被搞混的地方。
    """
    login(client)
    text = download_weekly_table(client, format="csv").content.decode("utf-8-sig")
    assert "65910.00" in text
    assert "2047" not in text


def test_the_weekly_table_export_does_not_stamp_rows_as_exported(client, user, data, session):
    """這份報表**不蓋章**。

    export_line 記的是「這筆錢進過哪一份 CRM 檔」，是防重複入帳的依據。一份
    給人核對的報表蓋上去，真的還沒發出去的錢會在畫面上看起來已經發過 ——
    而那個誤會要到下一期對不起來才會被發現。
    """
    from app.models import ExportLine

    login(client)
    assert download_weekly_table(client, format="csv").status_code == 200

    session.expire_all()
    assert session.scalars(select(ExportLine)).all() == []
    assert [p.export_code for p in session.scalars(select(WeeklyPayout))] == [None] * 3


def test_the_weekly_table_export_is_recorded_as_a_data_export(client, user, data, session):
    """誰帶走了什麼仍然查得到 —— 只是 kind 不是 CRM，/exports 上分得開。"""
    from app import exports as export_module
    from app.models import ExportRecord

    login(client)
    assert download_weekly_table(client, format="csv").status_code == 200

    session.expire_all()
    record = session.scalar(select(ExportRecord))
    assert record.kind == export_module.DATA
    assert record.source == "periods"
    assert record.row_count == 3


def test_the_weekly_table_export_puts_each_section_on_its_own_sheet(
    client, user, data, session
):
    """兩區欄位互斥，所以一區一張工作表 —— 跟畫面上分成兩張表同一個理由。"""
    import io

    import openpyxl

    report = session.scalar(select(WeeklyReport).where(
        WeeklyReport.period_start == date(2026, 12, 19)))
    contract = session.scalar(select(Contract).where(Contract.buy_account == "22501"))
    session.add(WeeklyPayout(
        contract_id=contract.id, report_id=report.id,
        period_start=date(2026, 12, 19), period_end=date(2026, 12, 25),
        section="perf3", payout_date=date(2026, 12, 23),
        bonus_3pct=1_800_000_000, entry_cost=200_000_000, subtotal=1_600_000_000,
        used_fx_rate="31.74", used_rate_coefficient="20"))
    session.commit()

    login(client)
    body = download_weekly_table(client, format="xlsx").content
    wb = openpyxl.load_workbook(io.BytesIO(body))

    assert wb.sheetnames == ["紅利", "業績 3%"]
    # 紅利區有 MT 扣帳、業績區沒有 —— 欄位是一區一份，不是聯集
    assert "MT扣帳(US$)" in [c.value for c in wb["紅利"][1]]
    assert "MT扣帳(US$)" not in [c.value for c in wb["業績 3%"][1]]
    assert "業績3%(NT$)" in [c.value for c in wb["業績 3%"][1]]


def test_the_weekly_table_export_works_on_an_estimate_without_finalising(
    client, user, payable, session
):
    """試算的期間也匯得出來，而且**不會**把這一期定案。

    與 CRM 那一份相反：那一份按下確認會先 _finalise（上傳 CRM 的錢必須對得回
    一份快照），這一份只是給人核對的報表，不該因為有人想看一眼就把一期凍起來。
    """
    login(client)
    before = session.scalar(select(func.count()).select_from(WeeklyReport))

    query = urlencode({"period": "2027-01-17", "period_end": "2027-01-23"})
    client.get(f"/periods/table-export?{query}&format=csv")
    response = client.post(f"/periods/table-export?{query}", data={"format": "csv"},
                           follow_redirects=False)

    assert response.status_code == 200, "應該直接拿到檔案"
    session.expire_all()
    assert session.scalar(select(func.count()).select_from(WeeklyReport)) == before


def test_an_estimate_still_offers_the_export_buttons(client, user, payable):
    """試算狀態也要給匯出 —— 後端早就支援（按下確認會先定案再產檔），
    擋住的只有模板。擋著等於把人卡在一個沒有按鈕可以解的狀態。
    """
    login(client)
    page = client.get(f"/periods?{ESTIMATE_SPAN}").text
    assert "/periods/export?" in page, "CRM 出入金匯出"
    assert "/periods/table-export?" in page, "表格原樣匯出"
