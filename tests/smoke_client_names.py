from datetime import date
from app.models import Contract

PASSWORD = "correct-horse-battery"

def login(client, u):
    return client.post("/login", data={"username": u, "password": PASSWORD},
                       follow_redirects=False)

def test_datalist(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")
    # 三張合約、兩個有名字、一個重複、一個 null
    for acct, name in (("1", "王小明"), ("2", "李美華"), ("3", "王小明"), ("4", None)):
        session.add(Contract(buy_account=acct, trade_date=date(2026, 12, 1),
                             client_name=name))
    session.commit()

    page = client.get("/contracts/new")
    assert page.status_code == 200
    assert 'list="client-names"' in page.text, "姓名欄沒掛上建議清單"
    assert '<option value="王小明">' in page.text
    assert '<option value="李美華">' in page.text
    # distinct：王小明只出現一次；null 不是可選值
    assert page.text.count('<option value="王小明">') == 1
    assert 'value="None"' not in page.text
    print("  建議清單 OK：", page.text.count("<option value="), "個選項（去重、濾掉 null）")

    # 仍然打得了新名字
    r = client.post("/contracts", data={
        "buy_account": "999", "trade_date": "2026-12-05", "client_name": "新客戶張三",
    }, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    assert session.query(Contract).filter_by(buy_account="999").one().client_name == "新客戶張三"
    print("  新客戶照打 OK")

    # 編輯頁也要有清單
    c = session.query(Contract).filter_by(buy_account="999").one()
    page = client.get(f"/contracts/{c.id}/edit")
    assert 'list="client-names"' in page.text
    print("  編輯頁也有清單 OK")
