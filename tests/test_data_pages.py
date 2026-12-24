from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.models import BonusPeriod, Contract, ImportBatch, SourceProfile


def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


def download_contracts(client, **params):
    """總表匯出也是兩段式：先看確認頁，再按確認。"""
    from urllib.parse import urlencode

    query = urlencode(params)
    client.get(f"/contracts/export?{query}")
    return client.post(f"/contracts/export?{query}", data=params, follow_redirects=False)


def download(client, **params):
    """走完兩段式匯出：先看確認頁，再按確認。回傳實際的檔案回應。

    篩選條件走 query string（路由讀的是 query_params），格式與金額欄走表單，
    跟畫面上那張表單一樣。
    """
    from urllib.parse import urlencode

    query = urlencode(params)
    client.get(f"/periods/export?{query}")
    return client.post(f"/periods/export?{query}", data=params, follow_redirects=False)


@pytest.fixture
def data(session):
    """兩張合約，其中一張有兩期的發放。"""
    session.add(SourceProfile(code="w", name="W", file_kind="xlsm", header_row=1))
    # 先落地：ImportBatch 與 SourceProfile 之間沒有 ORM relationship，只有 FK 欄位，
    # 同一個 flush 裡的插入順序不保證，會隨測試順序撞 FOREIGN KEY constraint
    session.flush()
    batch = ImportBatch(filename="w.xlsm", file_sha256="x" * 64, file_size=1,
                        profile_code="w", status="committed", uploaded_by="robert")
    session.add(batch)
    session.flush()

    a = Contract(buy_account="22168", trade_date=date(2026, 12, 21), sell_account="22169",
                 client_name="素", amount_usd=100_000_000_000, bonus_day="每月 22 號",
                 fx_rate="32.19")
    b = Contract(buy_account="22501", trade_date=date(2026, 11, 13), sell_account="22502",
                 client_name="憶3", amount_usd=20_000_000_000, bonus_day="每月 14 號",
                 fx_rate="31.74")
    session.add_all([a, b])
    session.flush()
    session.add_all([
        BonusPeriod(contract_id=a.id, period_start=date(2026, 12, 12),
                    period_end=date(2026, 12, 18), bonus=98_865_000_000,
                    subtotal=65_910_000_000, batch_id=batch.id),
        BonusPeriod(contract_id=a.id, period_start=date(2026, 12, 19),
                    period_end=date(2026, 12, 25), bonus=98_000_000_000,
                    subtotal=65_000_000_000, batch_id=batch.id),
        BonusPeriod(contract_id=b.id, period_start=date(2026, 12, 12),
                    period_end=date(2026, 12, 18), bonus=19_716_000_000,
                    subtotal=13_144_000_000, mt_debit=600_000_000, batch_id=batch.id),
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


def test_contracts_keyword_matches_account_or_name(client, user, data):
    login(client)
    assert "22501" not in client.get("/contracts?q=22168").text
    assert "22168" not in client.get("/contracts?q=憶3").text


def test_periods_page_lists_payouts_with_contract_details(client, user, data):
    login(client)
    page = client.get("/periods")
    # 期間發放要看得到它屬於哪張合約
    assert "22168" in page.text and "素" in page.text
    assert "2026-12-12" in page.text
    assert "600.00" in page.text  # MT扣帳


def test_periods_can_be_filtered_by_period(client, user, data):
    login(client)
    page = client.get("/periods?period_start=2026-12-19")
    assert "2026-12-19" in page.text
    assert "22501" not in page.text  # 那張合約只有 12-12 那期


def test_periods_offers_every_period_as_an_option(client, user, data):
    login(client)
    page = client.get("/periods")
    assert "2026-12-12" in page.text and "2026-12-19" in page.text


def test_empty_pages_say_so(client, user):
    login(client)
    assert "還沒有" in client.get("/contracts").text
    assert "還沒有" in client.get("/periods").text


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
    assert wb.sheetnames == ["每月 14 號", "每月 22 號"]
    assert wb["每月 22 號"].cell(row=2, column=2).value == "22168"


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
    assert lines[1].endswith("profit,2026-12-19~2026-12-25 小計")
    # 檔名帶日期與時分秒，對得回 /exports 那一筆
    import re
    assert re.search(r'filename="crm-\d{8}-\d{6}-\d{3}\.csv"',
                     response.headers["content-disposition"])


def test_export_respects_the_current_filter(client, user, data):
    login(client)
    text = download_contracts(client, format="csv", q="22501").content.decode("utf-8-sig")
    assert "22501" in text and "22168" not in text


def test_period_export_respects_the_period_filter(client, user, data):
    login(client)
    text = client.get("/periods/export?format=csv&period_start=2026-12-19").content.decode("utf-8-sig")
    assert "22168" in text
    assert "22501" not in text  # 那張合約只有 12-12 那期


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
    assert crm_log.detail["filters"] == {}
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
    assert "144054.00" in page       # 三列小計加起來


def test_filter_by_export_status(client, user, data):
    """週表可以只看沒出過的 —— 匯出沿用篩選，所以這同時也是排除重複的方法。

    「出過沒」是針對目前選的金額欄問的：用 MT 扣帳匯出過的列，在小計那一欄
    仍然是尚未匯出 —— 那是兩筆不同的錢。
    """
    login(client)
    download(client, format="csv", amount_field="mt_debit")   # 只有一列有 MT 扣帳

    not_yet = client.get("/periods?exported=no&amount_field=mt_debit").text
    assert "22501" not in not_yet       # 那列的 MT 扣帳出過了，被篩掉
    assert "22168" in not_yet

    already = client.get("/periods?exported=yes&amount_field=mt_debit").text
    assert "22501" in already
    assert "22168" not in already

    # 換成小計：MT 扣帳出過不代表小計出過，一列都不該被篩掉
    by_subtotal = client.get("/periods?exported=no&amount_field=subtotal").text
    assert "22501" in by_subtotal and "22168" in by_subtotal
    none_yet = client.get("/periods?exported=yes&amount_field=subtotal").text
    assert "22501" not in none_yet and "22168" not in none_yet


def test_export_skips_rows_that_already_went_out(client, user, data, session):
    """帶著 exported=no 匯出，出過的那些不會再出現在檔裡。"""
    from app.models import BonusPeriod

    login(client)
    first = download(client, format="csv")              # 三列小計全出
    assert len(first.content.decode("utf-8").strip().splitlines()) == 1 + 3

    # 再匯一次，這次排除出過的 —— 一列都不該剩
    again = download(client, format="csv", exported="no")
    assert again.status_code == 303                     # 沒有東西可匯，導回去

    session.expire_all()
    stamps = {p.export_file_name for p in session.scalars(select(BonusPeriod)).all()}
    assert len(stamps) == 1                             # 沒有人被第二份檔蓋過章


def test_preview_offers_a_one_click_exclude(client, user, data):
    login(client)
    download(client, format="csv", amount_field="mt_debit")

    page = client.get("/periods/export?format=csv&amount_field=mt_debit").text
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
    assert "22168" not in client.get("/contracts?exported=yes").text
    assert "22501" not in client.get("/contracts?exported=no").text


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
    client.get("/periods/export?format=csv")
    response = client.post(
        "/periods/export?format=csv",
        data={"format": "csv", "amount_field": "subtotal",
              "expected_rows": 99, "expected_net": 0},
        follow_redirects=False,
    )
    assert response.status_code == 303
    session.expire_all()
    assert session.scalars(select(ExportRecord)).all() == []
    assert "資料在你確認之前變了" in client.get("/periods").text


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
    from app.models import BonusPeriod, ExportRecord

    row = session.scalars(select(BonusPeriod).order_by(BonusPeriod.id)).first()
    row.subtotal = -5_000_000_000           # 這期是扣回
    session.commit()

    login(client)
    download(client, format="csv", amount_field="subtotal")
    session.expire_all()
    record = session.scalar(select(ExportRecord))
    # 65_000_000_000 + 13_144_000_000 - 5_000_000_000
    assert record.total_micros == 73_144_000_000


def test_preview_writes_nothing(client, user, data, session):
    """按了匯出又反悔，不能留下任何痕跡。

    瀏覽器在存檔視窗按取消，伺服器這邊收不到任何訊號 —— 所以登記與蓋章都
    不能發生在「按下匯出」的當下，要等使用者在確認頁再按一次。
    """
    from app.models import AuditLog, BonusPeriod, ExportRecord

    login(client)
    page = client.get("/periods/export?format=csv")
    assert page.status_code == 200
    assert "確認並下載" in page.text
    assert "144054.00" in page.text          # 總額先看得到

    session.expire_all()
    assert session.scalars(select(ExportRecord)).all() == []
    assert session.scalars(
        select(BonusPeriod).where(BonusPeriod.export_file_name.is_not(None))
    ).all() == []
    assert session.scalars(
        select(AuditLog).where(AuditLog.action == "export.create")
    ).all() == []


def test_preview_warns_about_rows_that_already_went_out(client, user, data):
    """同一批錢第二次要出去時，確認頁要講出來它上次出現在哪一份檔。"""
    login(client)
    first = download(client, format="csv", amount_field="mt_debit")
    file_name = first.headers["content-disposition"].split('filename="')[1].rstrip('"')

    page = client.get("/periods/export?format=csv&amount_field=mt_debit").text
    assert "先前已經匯出過" in page
    assert "重複入帳" in page
    assert file_name in page


def test_preview_refuses_to_offer_the_button_when_rows_are_invalid(client, user, data, session):
    from app.models import Contract

    session.query(Contract).filter_by(buy_account="22168").update({"buy_account": ""})
    session.commit()

    login(client)
    page = client.get("/periods/export?format=csv").text
    assert "不符合 CRM 的欄位規則" in page
    assert "account_number 必填" in page
    assert "<button type=\"submit\" disabled>" in page


def test_exported_rows_get_stamped_with_the_file_name(client, user, data, session):
    """匯出成功後，出現在檔裡的每一期都要記下自己在哪一份檔。"""
    from app.models import BonusPeriod, ExportRecord

    login(client)
    response = download(client, format="csv", amount_field="mt_debit")
    file_name = response.headers["content-disposition"].split('filename="')[1].rstrip('"')

    session.expire_all()
    stamped = session.scalars(
        select(BonusPeriod).where(BonusPeriod.export_file_name.is_not(None))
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
    assert code in client.get("/periods?amount_field=mt_debit").text
    assert code not in client.get("/periods?amount_field=subtotal").text


def test_preview_names_the_earlier_export(client, user, data, session):
    from app.models import ExportRecord

    login(client)
    download(client, format="csv", amount_field="mt_debit")
    code = session.scalar(select(ExportRecord.code))

    page = client.get("/periods/export?format=csv&amount_field=mt_debit").text
    assert "先前的匯出" in page
    assert code in page


def test_rows_left_out_of_the_file_stay_unmarked(client, user, data, session):
    """沒進到檔裡的列不能被蓋章，否則下次就以為它出過了。"""
    from app.models import BonusPeriod

    login(client)
    download(client, format="csv", amount_field="mt_debit")

    session.expire_all()
    unmarked = session.scalars(
        select(BonusPeriod).where(BonusPeriod.export_file_name.is_(None))
    ).all()
    assert len(unmarked) == 2
    assert all(p.mt_debit is None for p in unmarked)


def test_period_page_shows_which_rows_went_out(client, user, data):
    login(client)
    assert "尚未匯出" in client.get("/periods").text

    download(client, format="csv", amount_field="mt_debit")
    page = client.get("/periods?amount_field=mt_debit").text
    assert "crm-" in page            # 出過的那列顯示檔名
    assert "尚未匯出" in page        # 另外兩列還是空的


def test_a_blocked_export_stamps_nothing(client, user, data, session):
    """驗證沒過就沒有檔送出去，不能留下「出過了」的痕跡。"""
    from app.models import BonusPeriod, Contract

    session.query(Contract).filter_by(buy_account="22168").update({"buy_account": ""})
    session.commit()

    login(client)
    download(client, format="csv")

    session.expire_all()
    assert session.scalars(
        select(BonusPeriod).where(BonusPeriod.export_file_name.is_not(None))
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

    page = client.get("/periods").text
    assert "不符合 CRM 的欄位規則" in page
    assert "account_number 必填" in page


def test_export_says_so_when_the_chosen_field_is_all_empty(client, user, data):
    login(client)
    response = client.get("/periods/export?format=csv&amount_field=entry_cost",
                          follow_redirects=False)
    assert response.status_code == 303
    assert "沒有任何金額可以匯出" in client.get("/periods").text


def test_unknown_amount_field_is_refused(client, user, data):
    login(client)
    response = client.get("/periods/export?format=csv&amount_field=rm -rf",
                          follow_redirects=False)
    assert response.status_code == 303
    assert "不支援的金額欄位" in client.get("/periods").text


def test_blank_amount_field_falls_back_to_the_default(client, user, data):
    """按「清除」時下拉會送出空字串，不該變成錯誤。"""
    login(client)
    response = download(client, format="csv", amount_field="")
    assert response.status_code == 200
    assert "小計" in response.content.decode("utf-8")


def test_period_page_offers_the_amount_field_picker(client, user, data):
    login(client)
    page = client.get("/periods").text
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
        page = client.get(path).text
        assert "format=xlsx" in page and "format=csv" in page


def test_partial_returns_only_the_table_fragment(client, user, data):
    """即時篩選只換表格那一塊 —— 整頁重畫游標會跳掉。"""
    login(client)
    html = client.get("/contracts?partial=1").text
    assert "data-table" in html
    assert "<nav>" not in html and "<html" not in html


def test_filter_by_date_range(client, user, data):
    login(client)
    page = client.get("/contracts?trade_date.from=2026-12-01")
    assert "22168" in page.text and "22501" not in page.text


def test_filter_by_amount_range_in_dollars(client, user, data):
    login(client)
    page = client.get("/contracts?amount_usd.min=50000")
    assert "22168" in page.text and "22501" not in page.text


def test_filter_by_sell_account(client, user, data):
    login(client)
    page = client.get("/contracts?sell_account=22502")
    assert "22501" in page.text and "22168" not in page.text


def test_filter_by_fx_rate_is_numeric(client, user, data):
    login(client)
    # 匯率存字串，字典序會把 "9" 排在 "32.19" 後面
    page = client.get("/contracts?fx_rate.min=32")
    assert "22168" in page.text and "22501" not in page.text


def test_filter_by_bonus_day(client, user, data):
    login(client)
    page = client.get("/contracts?bonus_day=每月 14 號")
    assert "22501" in page.text and "22168" not in page.text


def test_bad_filter_value_is_shown_next_to_the_field(client, user, data):
    login(client)
    page = client.get("/contracts?amount_usd.min=abc&q=22168")
    # 壞條件不套用、其他條件照常生效，而且畫面要講出來
    assert "field-error" in page.text
    assert "22168" in page.text


def test_periods_filter_on_its_own_money_columns(client, user, data):
    login(client)
    page = client.get("/periods?bonus.min=90000")
    assert "22168" in page.text and "22501" not in page.text


def test_filters_component_is_shared_by_both_pages(client, user, data):
    login(client)
    for path in ("/contracts", "/periods"):
        page = client.get(path).text
        assert "data-filters" in page
        assert "/static/filters.js" in page
