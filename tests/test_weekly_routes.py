"""從總表產生週表的網頁流程：產生 → 顯示 → 重算。

計算規則本身由 test_weekly.py 拿 Eda 的 6 張真實週表釘死，這裡測的是流程：
期間入口、確認頁、寫入快照、重算時的保護。
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.models import Contract, WeeklyPayout, WeeklyReport

PERIOD = "2026-12-12"      # 20261212-20261218，與 Eda 的表名同一期
PERIOD_END = "2026-12-18"


def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


@pytest.fixture
def contracts(session):
    """兩張合約：一張進紅利區，一張因為紅利日不在這一期而不進。"""
    rows = [
        # 紅利日 12 號，進場超過一個月 → 12/12 發放
        Contract(buy_account="50234", trade_date=date(2026, 6, 11), sell_account="50235",
                 client_name="客戶AM5", amount_usd=10_000_000_000,
                 bonus_day_of_month=12, fx_rate="31.74",
                 rate_coefficient="20", bonus_days=30),
        # 紅利日 2 號，這一期（12～18）碰不到
        Contract(buy_account="50999", trade_date=date(2026, 5, 1), sell_account="51000",
                 client_name="客戶ZZ9", amount_usd=5_000_000_000,
                 bonus_day_of_month=2, fx_rate="31.00",
                 rate_coefficient="20", bonus_days=30),
    ]
    session.add_all(rows)
    session.commit()
    return rows


def generate(client, period=PERIOD, period_end=PERIOD_END):
    client.get(f"/periods/generate?period={period}&period_end={period_end}")
    return client.post("/periods/generate",
                       data={"period": period, "period_end": period_end},
                       follow_redirects=False)


def test_產生前確認頁講得出會產生幾列(client, user, contracts):
    login(client)
    page = client.get(f"/periods/generate?period={PERIOD}&period_end={PERIOD_END}")
    assert page.status_code == 200
    assert "會產生" in page.text
    # 20*30*31.74*10000/20000 = 9522 元
    assert "9,522" in page.text or "9522" in page.text


def test_產生之後快照只收這一期該發的那一列(client, user, session, contracts):
    login(client)
    assert generate(client).status_code == 303

    payouts = session.scalars(select(WeeklyPayout)).all()
    assert len(payouts) == 1
    assert payouts[0].contract_id == contracts[0].id
    assert payouts[0].payout_date == date(2026, 12, 12)
    assert payouts[0].subtotal == 9_522_000_000
    # 這一次實際用的值要留著，日後人工指定被改掉也說得清當時怎麼算的
    assert payouts[0].used_fx_rate == "31.74"
    assert payouts[0].used_rate_coefficient == "20"


def test_週表頁顯示系統算出來的那一期(client, user, contracts):
    login(client)
    generate(client)
    page = client.get(f"/periods?period={PERIOD}&period_end={PERIOD_END}")
    assert page.status_code == 200
    assert "系統從總表算出來的" in page.text
    assert "客戶AM5" in page.text
    assert "客戶ZZ9" not in page.text


def test_總表頁有期間入口與每列的發放連結(client, user, contracts):
    login(client)
    page = client.get("/contracts")
    assert 'action="/periods"' in page.text
    assert '/periods?q=50234' in page.text


def test_重算是更新同一列不是換一批新的(client, user, session, contracts):
    """export_line.source_id 綁的是這個 id。換一批新 id，已匯出的那些會回到
    「尚未匯出」，同一筆錢就會被再匯一次。"""
    login(client)
    generate(client)
    first = session.scalars(select(WeeklyPayout)).one().id

    session.expire_all()
    generate(client)
    rows = session.scalars(select(WeeklyPayout)).all()
    assert len(rows) == 1
    assert rows[0].id == first
    # 每重算一次留一筆表頭，重算的歷史查得到
    assert len(session.scalars(select(WeeklyReport)).all()) == 2


def test_重算時金額變了會列在確認頁(client, user, session, contracts):
    login(client)
    generate(client)

    # 人工指定一個不同的匯率 —— 第三段的網頁介面還沒做，直接改資料
    contract = session.scalars(select(Contract)).first()
    contract.override_fx_rate = "33.1"
    session.commit()

    page = client.get(f"/periods/generate?period={PERIOD}&period_end={PERIOD_END}")
    assert "金額會變動" in page.text
    assert "1 列" in page.text


def test_不能產生的角色拿不到確認頁(client, make_user, contracts):
    make_user("vera", role="viewer")
    login(client, "vera")
    assert client.get(f"/periods/generate?period={PERIOD}&period_end={PERIOD_END}"
                      ).status_code == 403


def test_只填開始就自動補成一期(client, user, session, contracts):
    """結束留空時補七天 —— 一期的預設長度，不用每次填兩格。"""
    login(client)
    assert generate(client, period=PERIOD, period_end="").status_code == 303

    payout = session.scalars(select(WeeklyPayout)).one()
    assert payout.period_start == date(2026, 12, 12)
    assert payout.period_end == date(2026, 12, 18)


def test_起訖自己填就照自己填的算(client, user, session, contracts):
    """對帳時會想看跨兩週或只看三天，期間不是非得七天。"""
    login(client)
    assert generate(client, period="2026-12-01", period_end="2026-12-31").status_code == 303

    payouts = session.scalars(select(WeeklyPayout)).all()
    assert {(p.period_start, p.period_end) for p in payouts} == {
        (date(2026, 12, 1), date(2026, 12, 31))
    }
    # 整個 12 月都收得到，兩張合約的紅利日（12 號、2 號）各發一次
    assert sorted(p.payout_date for p in payouts) == [date(2026, 12, 2), date(2026, 12, 12)]


def test_補算兩年前那一期不會被擋掉(client, user, contracts):
    """合約最早的進場日在三年前，舊的那一期本來就該算得出來。"""
    login(client)
    page = client.get("/periods/generate?period=2023-09-09&period_end=2023-09-15",
                      follow_redirects=False)
    assert page.status_code == 200
    assert "2023-09-09 ～ 2023-09-15" in page.text


def test_週表頁的期間起訖都看得到(client, user, contracts):
    login(client)
    page = client.get("/periods?period=2026-12-12&period_end=2026-12-18")
    assert 'name="period" value="2026-12-12"' in page.text
    assert 'name="period_end" value="2026-12-18"' in page.text


def test_期間亂填就退回週表(client, user, contracts):
    login(client)
    response = client.get("/periods/generate?period=not-a-date", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/periods"
