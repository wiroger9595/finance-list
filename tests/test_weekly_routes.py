"""從總表產生週表的網頁流程：產生 → 顯示 → 重算。

計算規則本身由 test_weekly.py 拿 Eda 的 6 張真實週表釘死，這裡測的是流程：
期間入口、確認頁、寫入快照、重算時的保護。
"""

from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import func, select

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


def test_週表頁顯示系統算出來的那一期(client, user, contracts):
    login(client)
    # 不必先定案 —— 沒快照的期間直接顯示試算
    page = client.get(f"/periods?period={PERIOD}&period_end={PERIOD_END}")
    assert page.status_code == 200
    assert "系統從總表算出來的" in page.text
    # 篩選列的 datalist 會列出現有的帳號與姓名，判斷列在不在只能看表格那一塊
    shown = page.text.split("data-table", 1)[-1]
    assert "客戶AM5" in shown
    assert "客戶ZZ9" not in shown


def test_總表頁沒有逐列的發放連結(client, user, contracts):
    """逐列的「發放」連結拔掉了（使用者決定，2026-12-29）。

    它只帶帳號不帶期間，所以用的是本期 —— 而一張合約一個月只發一次，點下去
    四次有三次是空白。要看發放走導覽列的「週表」。
    """
    login(client)
    page = client.get("/contracts")
    assert "/periods?q=" not in page.text


def test_週表頁的期間起訖都看得到(client, user, contracts):
    login(client)
    page = client.get("/periods?period=2026-12-12&period_end=2026-12-18")
    assert 'name="period" value="2026-12-12"' in page.text
    assert 'name="period_end" value="2026-12-18"' in page.text


def _import_master(session, rows):
    """灌一批已確認的總表匯入，連 raw_record 一起 —— collisions 讀的是它。"""
    from app.models import FieldMapping, ImportBatch, RawRecord, SourceProfile

    profile = session.get(SourceProfile, "w-master-t")
    if profile is None:
        profile = SourceProfile(code="w-master-t", name="W 總表", file_kind="xlsx",
                                header_row=3)
        session.add(profile)
        session.add(FieldMapping(profile_code="w-master-t", source_column="帳 號A",
                                 target_field="buy_account", transform="account_no"))
        session.flush()
    batch = ImportBatch(filename="m.xlsx", file_sha256="m" * 64, file_size=1,
                        profile_code="w-master-t", status="committed", uploaded_by="robert")
    session.add(batch)
    session.flush()
    fields = {"amount_usd": 5_000_000_000, "fx_rate": "32.0",
              "rate_coefficient": "20", "bonus_days": 30, "bonus_day_of_month": 12}
    landed = set()
    for n, (account, entry) in enumerate(rows, start=4):
        session.add(RawRecord(
            batch_id=batch.id, source_row_number=n,
            normalized={"buy_account": account, "trade_date": entry.isoformat(), **fields},
            raw={},
        ))
        # 真實匯入會把撞號的列合併成一張合約 —— collisions 比的就是
        # 「原始列」與「進得了資料庫的列」的落差，少建這一半就測不到東西
        if account and (account, entry) not in landed:
            landed.add((account, entry))
            session.add(Contract(buy_account=account, trade_date=entry, **fields))
    session.commit()
    return batch


def test_rows_with_different_accounts_are_not_a_collision(session):
    """同一天進場但帳號不同 —— 那是不同客戶，不是撞號。

    _raw_rows 曾經漏掉 buy_account（它不在 SOURCE_FIELDS 裡），於是每一列的
    帳號都是 None，同一天的列全部被算成撞號：372 列報出 155 筆，真正的只有 2 筆。
    """
    from app import weekly_reports

    _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50002", date(2026, 10, 21)),
        ("50003", date(2026, 10, 21)),
    ])
    got = weekly_reports.collisions(session, period_start=date(2026, 12, 12),
                                    period_end=date(2026, 12, 18))
    assert got.merged_rows == 0, f"不該有撞號，卻報了 {got.merged_rows}：{got.groups}"


def test_the_same_account_on_the_same_day_is_a_collision(session):
    """真的撞號才算：同一個帳號、同一天兩列。"""
    from app import weekly_reports

    _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),      # 撞
        ("50002", date(2026, 10, 21)),
    ])
    got = weekly_reports.collisions(session, period_start=date(2026, 12, 12),
                                    period_end=date(2026, 12, 18))
    assert got.merged_rows == 1
    assert got.groups and got.groups[0].startswith("50001")


def test_a_row_without_an_account_is_not_lumped_with_the_others(session):
    """帳號空白的列（小計列之類）彼此之間不算撞號。"""
    from app import weekly_reports

    _import_master(session, [
        (None, date(2026, 10, 21)),
        (None, date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),
    ])
    got = weekly_reports.collisions(session, period_start=date(2026, 12, 12),
                                    period_end=date(2026, 12, 18))
    assert got.merged_rows == 0, f"空帳號被當成撞號了：{got.groups}"


def test_a_period_that_loses_nothing_is_not_called_incomplete(session):
    """撞號存在、但沒影響到這一期 —— 這一期就不是「不完整」。

    merged_rows 數的是整份總表（全域），而紅字說的是「這一期」。每一期都喊
    狼來了，真正少發的那兩期反而被淹掉。
    """
    from app import weekly_reports

    # 兩列撞號，但它們的紅利日是 12 號 —— 不會落在 1 月那一期
    _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),
    ])
    got = weekly_reports.collisions(session, period_start=date(2027, 1, 16),
                                    period_end=date(2027, 1, 22))
    assert got.merged_rows == 1, "整份總表的撞號數照樣要數得出來"
    assert got.affected_rows == 0, "這一期沒有少掉任何一列"
    assert got.shortfall_twd == 0


def test_a_period_that_does_lose_rows_says_how_many(session):
    from app import weekly_reports

    _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),      # 同身分、同樣會在這一期發
    ])
    got = weekly_reports.collisions(session, period_start=date(2026, 12, 12),
                                    period_end=date(2026, 12, 18))
    assert got.affected_rows == 1
    assert got.shortfall_twd > 0


def test_generate_stays_quiet_when_this_period_loses_nothing(client, user, session, contracts):
    """按下產生時，沒影響到的期間不該跳紅字。"""
    _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),
    ])
    login(client)
    client.post("/periods/generate",
                data={"period": "2027-01-16", "period_end": "2027-01-22"},
                follow_redirects=False)
    page = client.get("/periods?period=2027-01-16&period_end=2027-01-22").text
    assert "這一期的金額是不完整的" not in page


def test_a_row_without_an_account_does_not_inflate_the_shortfall(session):
    """空帳號列的錢不該被算成「撞號少發的」。

    merged_rows 已經跳過沒身分的列了，但 shortfall 曾經還是拿整份原始檔去
    算 —— 畫面就會寫「1 列撞號，少發 9,600」，而其中 3,200 來自同一段程式
    剛剛才宣告「不是撞號」的那一列。三個數字要講同一組列。
    """
    from app.models import RawRecord
    from app import weekly_reports

    batch = _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),      # 真撞號
    ])
    before = weekly_reports.collisions(session, period_start=date(2026, 12, 12),
                                       period_end=date(2026, 12, 18))

    # 同一批再多一列帳號空白的（小計列之類）。它進不了 contract，但原因是
    # 「沒有身分」，跟撞號無關 —— 三個數字都不該因為它而變
    session.add(RawRecord(
        batch_id=batch.id, source_row_number=99,
        normalized={"buy_account": None, "trade_date": "2026-10-21",
                    "amount_usd": 5_000_000_000, "fx_rate": "32.0",
                    "rate_coefficient": "20", "bonus_days": 30,
                    "bonus_day_of_month": 12},
        raw={},
    ))
    session.commit()
    after = weekly_reports.collisions(session, period_start=date(2026, 12, 12),
                                      period_end=date(2026, 12, 18))

    assert before.merged_rows == after.merged_rows == 1
    assert before.affected_rows == after.affected_rows == 1
    assert after.shortfall_twd == before.shortfall_twd, (
        f"空帳號列的錢被算進少發：{after.shortfall_twd} vs {before.shortfall_twd}"
    )


def test_a_finished_period_does_not_nag(client, user, contracts, monkeypatch):
    """已經過完的一期是正常用法，不要每次都跳框。"""
    import app.periods as period_rules

    monkeypatch.setattr(period_rules, "today", lambda: date(2026, 12, 29))
    login(client)
    page = client.get("/periods/generate?period=2026-12-19&period_end=2026-12-25").text
    assert "這一期還沒結束" not in page


# ─── 匯出時自動定案（2026-12-29）──────────────────────────────────────────

def test_export_finalises_the_period_when_there_is_no_snapshot(client, user, session, contracts):
    """只有一顆按鈕：按匯出就順便把這一期定案。

    拆成「產生」「匯出」兩步時，每次都得先產生再匯出 —— 兩個動作做一件事。
    """
    from app.models import WeeklyReport

    login(client)
    assert session.scalar(select(func.count()).select_from(WeeklyReport)) == 0

    query = f"period={PERIOD}&period_end={PERIOD_END}"
    client.get(f"/periods/export?{query}&format=csv")
    response = client.post(f"/periods/export?{query}", data={"format": "csv"},
                           follow_redirects=False)

    assert response.status_code == 200, "應該直接拿到檔案"
    session.expire_all()
    saved = session.scalars(select(WeeklyReport)).all()
    assert len(saved) == 1, "匯出要順便留下快照"
    assert saved[0].period_start.isoformat() == PERIOD


def test_export_does_not_overwrite_an_existing_snapshot(client, user, session, contracts):
    """已經有快照就用舊的 —— 那是已經發出去的錢，重算會把它洗掉。"""
    from app.models import WeeklyReport

    login(client)
    query = f"period={PERIOD}&period_end={PERIOD_END}"
    client.get(f"/periods/export?{query}&format=csv")
    client.post(f"/periods/export?{query}", data={"format": "csv"}, follow_redirects=False)
    session.expire_all()
    first = session.scalars(select(WeeklyReport)).one()

    client.post(f"/periods/export?{query}", data={"format": "csv"}, follow_redirects=False)
    session.expire_all()
    after = session.scalars(select(WeeklyReport)).all()
    assert len(after) == 1, f"不該再寫一份快照，現在有 {len(after)} 份"
    assert after[0].id == first.id


def test_there_is_no_separate_generate_button(client, user, contracts):
    """畫面上只剩一顆按鈕。"""
    login(client)
    page = client.get(f"/periods?period={PERIOD}&period_end={PERIOD_END}").text
    assert "產生週表" not in page


@pytest.mark.parametrize("method", ["get", "post"])
def test_the_generate_routes_are_gone(client, user, method):
    """路由也要拿掉，不然按鈕沒了但網址還打得進去。

    打 HTTP 看 404 而不是翻 app.routes —— 這個 FastAPI 版本把 include_router
    包成 _IncludedRouter，身上沒有扁平的 path，翻它會空過。
    """
    login(client)
    response = getattr(client, method)("/periods/generate", follow_redirects=False)
    assert response.status_code == 404


# ─── 產生頁的警告搬到匯出確認頁（2026-12-29）──────────────────────────────

def _confirm_page(client, period=PERIOD, period_end=PERIOD_END, **extra):
    from urllib.parse import urlencode

    query = urlencode({"period": period, "period_end": period_end,
                       "format": "csv", **extra})
    return client.get(f"/periods/export?{query}").text


def test_an_unfinished_period_says_so_before_you_export(client, user, contracts, monkeypatch):
    """還沒過完的一期，按匯出之前要先講一聲。

    匯出會順便定案，而快照是已發放的錢的憑據（spec §3）—— 把一個還在進行中
    的期間定案，之後剩下那幾天的合約就不會進去了。這段警告本來在產生頁，
    那一頁拿掉之後要跟著搬過來，不能就這樣消失。
    """
    import app.routes.data as data_routes

    # 今天落在 PERIOD（12/12~12/18）中間 —— fixture 的合約在那一期算得出列
    monkeypatch.setattr(data_routes, "_today", lambda: date(2026, 12, 15))
    login(client)
    assert "這一期還沒結束" in _confirm_page(client)


def test_a_finished_period_says_nothing_about_being_unfinished(client, user, contracts,
                                                               monkeypatch):
    import app.routes.data as data_routes

    monkeypatch.setattr(data_routes, "_today", lambda: date(2027, 3, 1))
    login(client)
    assert "這一期還沒結束" not in _confirm_page(client)


def test_blocked_rows_are_listed_before_you_export(client, user, session, contracts):
    """算不出來被擋住的列要看得到 —— 它們不會出現在檔案裡，但人要知道。"""
    # 多一張算不出來的合約（係數不是數字），好的那張照樣有列可以匯出
    session.add(Contract(
        buy_account="50999", sell_account="51000", client_name="客戶壞掉",
        trade_date=date(2026, 6, 11), amount_usd=5_000_000_000,
        bonus_day_of_month=12, fx_rate="32.0", rate_coefficient="", bonus_days=30,
    ))
    session.commit()

    login(client)
    assert "擋住不發" in _confirm_page(client)


def test_the_collision_warning_shows_before_you_export(client, user, session):
    """撞號少發的警告也要搬過來。

    **不用 contracts fixture**：collisions 是拿「最近一批匯入的原始列」比
    「DB 裡全部的合約」，混進不屬於那一批的合約會讓兩邊對不起來（shortfall
    會變負的）。這裡只放匯入進來的那些。
    """
    # _import_master 造的合約紅利日是 12 號 → 會落在 PERIOD（12/12~12/18），
    # 撞號才會真的害這一期少發。不影響這一期的撞號本來就不該報（見上面那組）。
    _import_master(session, [
        ("50001", date(2026, 10, 21)),
        ("50001", date(2026, 10, 21)),
    ])
    login(client)
    page = _confirm_page(client)
    assert "撞號" in page, "這一期真的少發，確認頁要講"


# ─── 重算已定案的期間（2026-12-29）────────────────────────────────────────

def _export(client, *, period=PERIOD, period_end=PERIOD_END, **data):
    from urllib.parse import urlencode

    query = urlencode({"period": period, "period_end": period_end})
    client.get(f"/periods/export?{query}&format=csv")
    return client.post(f"/periods/export?{query}", data={"format": "csv", **data},
                       follow_redirects=False)


def test_the_confirm_page_shows_what_a_recompute_would_change(client, user, session,
                                                              contracts):
    """快照存在、但總表後來改了 —— 確認頁要列出差在哪，不然人不知道有得選。"""
    login(client)
    _export(client)                                   # 先定案一次

    row = session.scalars(select(Contract)).first()
    row.amount_usd = row.amount_usd * 2               # 總表改了
    session.commit()

    page = client.get(f"/periods/export?period={PERIOD}&period_end={PERIOD_END}"
                      "&format=csv").text
    assert "用最新的總表重算" in page
    assert "金額會變" in page


def test_nothing_offered_when_the_numbers_still_match(client, user, session, contracts):
    login(client)
    _export(client)
    page = client.get(f"/periods/export?period={PERIOD}&period_end={PERIOD_END}"
                      "&format=csv").text
    assert "用最新的總表重算" not in page


def test_recompute_updates_the_snapshot_in_place(client, user, session, contracts):
    """勾了才覆寫，而且是更新同一份快照不是再開一份。"""
    from app.models import WeeklyReport

    login(client)
    _export(client)
    session.expire_all()
    before = session.scalars(select(WeeklyPayout)).one()
    was = before.subtotal

    row = session.scalars(select(Contract)).first()
    row.amount_usd = row.amount_usd * 2
    session.commit()

    _export(client, recompute="1")
    session.expire_all()
    after = session.scalars(select(WeeklyPayout)).one()
    assert after.id == before.id, "要更新同一列，不是換一批新的"
    assert after.subtotal != was, "數字要跟著總表更新"
    assert session.scalar(select(func.count()).select_from(WeeklyReport)) == 2, (
        "重算要留下第二份 WeeklyReport —— 誰在什麼時候重算的要查得到"
    )


def test_without_the_box_the_snapshot_is_left_alone(client, user, session, contracts):
    """沒勾就不動 —— 那是已經發出去的錢。"""
    login(client)
    _export(client)
    session.expire_all()
    was = session.scalars(select(WeeklyPayout)).one().subtotal

    row = session.scalars(select(Contract)).first()
    row.amount_usd = row.amount_usd * 2
    session.commit()

    _export(client)                                   # 沒帶 recompute
    session.expire_all()
    assert session.scalars(select(WeeklyPayout)).one().subtotal == was
