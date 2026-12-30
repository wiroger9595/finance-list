"""人工建檔那張表單的行為。服務層的規則在 app/contract_entry.py 裡，
這裡測的是「被退回之後畫面上還剩什麼」—— 退回時路由刻意不 redirect，就是為了
把填到一半的值留在表單上。
"""
from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy import select

from app.models import Client, Contract


def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


@pytest.fixture
def two_clients(session):
    a = Client(name="王小明", code="BKS-AAAAAA")
    b = Client(name="李四", code="BKS-BBBBBB")
    session.add_all([a, b])
    session.commit()
    return a, b


# 紅利日號數與狀態只能填一個 —— 兩個都給就一定被退回
REJECTED = {"bonus_day_of_month": "5", "bonus_status": "出金"}


def test_a_rejected_create_keeps_the_chosen_client_selected(client, user, two_clients):
    """其餘 12 欄都留著，客戶卻掉回「請選擇」的話，使用者只會再被退一次。"""
    login(client)
    chosen, _ = two_clients

    response = client.post("/contracts", data={
        "buy_account": "99001", "trade_date": "2026-12-30",
        "client_code": chosen.code, **REJECTED,
    })

    assert response.status_code == 200
    assert f'<option value="{chosen.code}" selected>' in response.text


def test_a_rejected_edit_keeps_the_chosen_client_selected(client, user, session, two_clients):
    """編輯那條路同樣會退回，留的要是這次選的人，不是合約原本掛的那位。"""
    login(client)
    original, picked = two_clients
    client.post("/contracts", data={
        "buy_account": "55001", "trade_date": "2026-12-30",
        "client_code": original.code,
    }, follow_redirects=False)
    contract = session.scalar(select(Contract).where(Contract.buy_account == "55001"))

    response = client.post(f"/contracts/{contract.id}/edit", data={
        "client_code": picked.code, **REJECTED,
    })

    assert response.status_code == 200
    assert f'<option value="{picked.code}" selected>' in response.text


def test_the_edit_form_preselects_the_contracts_own_client(client, user, session, two_clients):
    """沒被退回的那條路也要選對人。

    被退回時 values 來自表單，正常載入時來自 contract —— 兩條路都要選中同一個人。
    """
    login(client)
    chosen, _ = two_clients
    client.post("/contracts", data={
        "buy_account": "55002", "trade_date": "2026-12-30",
        "client_code": chosen.code,
    }, follow_redirects=False)
    contract = session.scalar(select(Contract).where(Contract.buy_account == "55002"))

    response = client.get(f"/contracts/{contract.id}/edit")

    assert f'<option value="{chosen.code}" selected>' in response.text


def test_a_rejected_create_keeps_the_other_fields_too(client, user, two_clients):
    """這張表單 13 欄，退回時值不留的話比錯誤本身更氣人。"""
    login(client)
    chosen, _ = two_clients

    response = client.post("/contracts", data={
        "buy_account": "99002", "trade_date": "2026-12-30",
        "client_code": chosen.code, "doc_no": "A-123", "remark": "新簽",
        **REJECTED,
    })

    assert 'value="A-123"' in response.text
    assert "新簽" in response.text


def test_contracts_created_through_the_form_stay_editable(client, user, session, two_clients):
    """沒有任何批次背書過，所以還能改 —— 這是 is_manual 的全部意思。"""
    login(client)
    chosen, _ = two_clients
    client.post("/contracts", data={
        "buy_account": "99003", "trade_date": "2026-12-30",
        "client_code": chosen.code,
    }, follow_redirects=False)

    contract = session.scalar(select(Contract).where(Contract.buy_account == "99003"))
    assert contract.is_manual
    assert contract.client_code == chosen.code
    assert contract.client_name == "王小明"
    assert contract.trade_date == date(2026, 12, 30)
