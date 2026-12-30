"""手動建檔的端到端煙霧測試。跑完就丟，不進 repo。"""
from __future__ import annotations

from datetime import date

import pytest

from app.models import AuditLog, Contract

PASSWORD = "correct-horse-battery"


def login(client, username):
    return client.post("/login", data={"username": username, "password": PASSWORD},
                       follow_redirects=False)


def test_operator_can_create_edit_and_weekly_sees_it(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")

    # 1. 新增頁打得開
    page = client.get("/contracts/new")
    assert page.status_code == 200, page.status_code
    assert "手動新增合約" in page.text
    # 對帳欄不該出現在表單裡
    assert 'name="subtotal"' not in page.text
    assert 'name="amount_twd"' not in page.text

    # 2. 建一張：金額用「元」填，DB 要變成 micro-USD
    r = client.post("/contracts", data={
        "buy_account": "008123", "trade_date": "2026-12-01",
        "client_name": "王小明", "amount_usd": "2500",
        "fx_rate": "33.1", "rate_coefficient": "20",
        "bonus_day_of_month": "2", "bonus_days": "30",
        "receipt_note": "月領", "remark": "新簽約，總表還沒帶到",
    }, follow_redirects=False)
    assert r.status_code == 303, (r.status_code, r.text[:500])

    c = session.query(Contract).filter_by(buy_account="008123").one()
    assert c.amount_usd == 2_500_000_000, c.amount_usd   # micro-USD
    assert c.fx_rate == "33.1"
    assert c.is_manual is True
    assert c.first_seen_batch_id is None
    print("  建立 OK：micro-USD =", c.amount_usd, "is_manual =", c.is_manual)

    # 前導零要留著
    assert c.buy_account == "008123"

    # 3. 稽核有留痕
    log = session.query(AuditLog).filter_by(action="contract.created").one()
    assert log.actor == "fin"
    assert log.object_id == "008123@2026-12-01"
    print("  稽核 OK：", log.action, log.object_id, log.detail)

    # 4. 編輯頁預填，金額要還原成元（不是 2500000000）
    page = client.get(f"/contracts/{c.id}/edit")
    assert page.status_code == 200
    assert 'value="2500' in page.text, "金額沒還原成元"
    assert "2500000000" not in page.text, "金額變成一百萬倍了"
    print("  編輯頁預填 OK")

    # 5. 改金額
    r = client.post(f"/contracts/{c.id}/edit", data={
        "client_name": "王小明", "amount_usd": "3000",
        "fx_rate": "33.1", "rate_coefficient": "20",
        "bonus_day_of_month": "2", "bonus_days": "30",
        "receipt_note": "月領", "remark": "改金額",
    }, follow_redirects=False)
    assert r.status_code == 303, r.text[:500]
    session.expire_all()
    c = session.query(Contract).filter_by(buy_account="008123").one()
    assert c.amount_usd == 3_000_000_000, c.amount_usd
    log = session.query(AuditLog).filter_by(action="contract.updated").one()
    assert log.detail["differences"]["amount_usd"] == [2_500_000_000, 3_000_000_000]
    print("  修改 + 差異稽核 OK：", log.detail["differences"])

    # 6. 週報表算得到它（2026-12-26~2027-01-01 這期，紅利日 2 號 -> 1/2 不在期內，
    #    改抓 12/26~1/1 內的號數；用 12/01 進場 + 每月 2 號，取 2027-01-02 那期）
    from app import weekly
    rows = [{
        "id": c.id, "trade_date": c.trade_date,
        "bonus_day_of_month": c.bonus_day_of_month, "amount_usd": c.amount_usd,
        "fx_rate": c.fx_rate, "rate_coefficient": c.rate_coefficient,
        "bonus_days": c.bonus_days, "override_fx_rate": None,
        "override_rate_coefficient": None,
    }]
    report = weekly.generate(rows, period_start=date(2027, 1, 2), period_end=date(2027, 1, 8))
    assert report.lines, f"週報表沒算出這張合約：blocked={report.blocked}"
    print("  週報表 OK：", report.lines[0].section, report.lines[0].payout_date,
          "紅利 micros =", report.lines[0].bonus)


def test_import_built_contract_cannot_be_hand_edited(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")
    # 真的建一個批次：FK 是開的，掛空號 batch_id 進不去
    from app.models import ImportBatch, SourceProfile
    session.add(SourceProfile(code="w_master", name="總表", file_kind="xlsx"))
    batch = ImportBatch(filename="x.xlsx", file_sha256="a" * 64, file_size=1,
                        profile_code="w_master", status="committed", uploaded_by="fin")
    session.add(batch)
    session.flush()
    c = Contract(buy_account="009", trade_date=date(2026, 11, 1),
                 first_seen_batch_id=batch.id, last_seen_batch_id=batch.id)
    session.add(c)
    session.commit()

    page = client.get(f"/contracts/{c.id}/edit", follow_redirects=False)
    assert page.status_code == 303, page.status_code
    r = client.post(f"/contracts/{c.id}/edit", data={"client_name": "駭"},
                    follow_redirects=False)
    session.expire_all()
    assert session.get(Contract, c.id).client_name is None, "匯入的合約被改掉了"
    print("  匯入建的擋下 OK（GET 303、POST 不生效）")


def test_duplicate_identity_is_rejected(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")
    data = {"buy_account": "100", "trade_date": "2026-12-01"}
    assert client.post("/contracts", data=data, follow_redirects=False).status_code == 303
    r = client.post("/contracts", data=data, follow_redirects=False)
    assert r.status_code == 200, "重複身分應該退回表單而不是 303"
    assert "已經存在" in r.text
    assert session.query(Contract).filter_by(buy_account="100").count() == 1
    print("  重複身分擋下 OK")


def test_bonus_day_and_status_are_mutually_exclusive(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")
    r = client.post("/contracts", data={
        "buy_account": "200", "trade_date": "2026-12-01",
        "bonus_day_of_month": "2", "bonus_status": "出金",
    }, follow_redirects=False)
    assert r.status_code == 200 and "只能填一個" in r.text
    assert session.query(Contract).filter_by(buy_account="200").count() == 0
    print("  號數/狀態互斥 OK")


def test_reviewer_and_viewer_are_locked_out(client, make_user):
    for role in ("reviewer", "viewer"):
        make_user(f"u_{role}", role=role)
        login(client, f"u_{role}")
        assert client.get("/contracts/new", follow_redirects=False).status_code == 403, role
        client.post("/logout")
    print("  reviewer/viewer 擋下 OK")


def test_manual_contract_becomes_readonly_once_an_import_overwrites_it(
    client, make_user, session
):
    """第 1 節那條規則：被總表覆蓋過就不能再手改。"""
    from app.models import ImportBatch, SourceProfile

    make_user("fin", role="operator")
    login(client, "fin")
    client.post("/contracts", data={"buy_account": "300", "trade_date": "2026-12-01"},
                follow_redirects=False)
    c = session.query(Contract).filter_by(buy_account="300").one()
    assert c.is_manual is True
    assert client.get(f"/contracts/{c.id}/edit").status_code == 200

    # writing.py 覆蓋既有合約時做的就是這件事
    session.add(SourceProfile(code="w_master", name="總表", file_kind="xlsx"))
    batch = ImportBatch(filename="x.xlsx", file_sha256="b" * 64, file_size=1,
                        profile_code="w_master", status="committed", uploaded_by="fin")
    session.add(batch)
    session.flush()
    c.last_seen_batch_id = batch.id
    session.commit()

    session.expire_all()
    c = session.query(Contract).filter_by(buy_account="300").one()
    assert c.is_manual is False
    assert client.get(f"/contracts/{c.id}/edit", follow_redirects=False).status_code == 303
    print("  覆蓋後轉唯讀 OK")
