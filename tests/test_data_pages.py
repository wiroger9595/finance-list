from __future__ import annotations

from datetime import date

import pytest

from app.models import BonusPeriod, Contract, ImportBatch, SourceProfile


def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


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
    response = client.get("/contracts/export?format=xlsx")
    assert response.status_code == 200
    assert "spreadsheetml" in response.headers["content-type"]
    assert "contracts" in response.headers["content-disposition"]

    wb = openpyxl.load_workbook(io.BytesIO(response.content))
    # 一個紅利日一張工作表
    assert wb.sheetnames == ["每月 14 號", "每月 22 號"]
    assert wb["每月 22 號"].cell(row=2, column=2).value == "22168"


def test_periods_export_csv(client, user, data):
    login(client)
    response = client.get("/periods/export?format=csv")
    assert response.status_code == 200
    text = response.content.decode("utf-8-sig")
    assert text.splitlines()[0].startswith("紅利日,")
    assert "22168" in text


def test_export_respects_the_current_filter(client, user, data):
    login(client)
    text = client.get("/contracts/export?format=csv&q=22501").content.decode("utf-8-sig")
    assert "22501" in text and "22168" not in text


def test_period_export_respects_the_period_filter(client, user, data):
    login(client)
    text = client.get("/periods/export?format=csv&period_start=2026-12-19").content.decode("utf-8-sig")
    assert "22168" in text
    assert "22501" not in text  # 那張合約只有 12-12 那期


def test_unknown_export_format_is_refused(client, user, data):
    login(client)
    assert client.get("/contracts/export?format=pdf", follow_redirects=False).status_code == 303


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
