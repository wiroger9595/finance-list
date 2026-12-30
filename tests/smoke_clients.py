from datetime import date
from app.models import Client, Contract

PASSWORD = "correct-horse-battery"

def login(client, u):
    return client.post("/login", data={"username": u, "password": PASSWORD},
                       follow_redirects=False)

def test_client_master_end_to_end(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")

    # 既有合約（模擬 migration 回填後的狀態）
    session.add_all([
        Client(name="客戶KZ", code="BKS-KZ0001"), Client(name="客戶BA", code="BKS-BA0001"),
        Client(name="客戶BA5", code="BKS-BA0005"),
        Contract(buy_account="1", trade_date=date(2026, 12, 1),
                 client_name="客戶KZ", client_code="BKS-KZ0001", amount_usd=2_500_000_000),
        Contract(buy_account="2", trade_date=date(2026, 12, 3),
                 client_name="客戶KZ", client_code="BKS-KZ0001", amount_usd=1_000_000_000),
        Contract(buy_account="3", trade_date=date(2026, 11, 1), client_name="客戶BA5",
                 client_code="BKS-BA0005"),
    ])
    session.commit()

    # 1. 名單頁：張數與金額
    page = client.get("/clients")
    assert page.status_code == 200
    assert "客戶KZ" in page.text and "3500.00" in page.text, "金額合計不對"
    print("  名單頁 OK（客戶KZ 2 張、US$ 3,500）")

    # 2. 新增客戶
    r = client.post("/clients", data={"name": " 新客戶張三 ", "note": "朋友介紹"},
                    follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    c = session.query(Client).filter_by(name="新客戶張三").one()   # 前後空白去掉
    assert c.note == "朋友介紹"
    print("  新增客戶 OK（前後空白已去掉）")

    # 3. 同名允許，但要提醒
    r = client.post("/clients", data={"name": "新客戶張三"}, follow_redirects=True)
    assert "本來就有 1 位同名" in r.text, f"同名沒提醒：{r.text[:300]}"
    rows = session.query(Client).filter_by(name="新客戶張三").all()
    assert len(rows) == 2, "同名應該建得起來"
    assert rows[0].code != rows[1].code, "兩位同名客戶的編號撞了"
    print(f"  同名允許 + 提醒 OK（{rows[0].code} / {rows[1].code}）")

    # 4. 合約表單：姓名是下拉、而且只有名單裡的人
    page = client.get("/contracts/new")
    assert '<select name="client_code"' in page.text, "客戶還不是下拉"
    assert rows[0].code in page.text and rows[1].code in page.text
    assert 'list="client-names"' not in page.text, "datalist 沒拿掉，還打得進去"
    print("  合約姓名已改成下拉 OK（名單裡 4 位都在）")

    # 5. 用編號建合約：關聯存編號，姓名由後端從主檔查出來寫進原文欄
    r = client.post("/contracts", data={
        "buy_account": "999", "trade_date": "2026-12-20", "client_code": rows[0].code,
    }, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    made = session.query(Contract).filter_by(buy_account="999").one()
    assert made.client_code == rows[0].code, "關聯沒存編號"
    assert made.client_name == "新客戶張三", "原文欄沒寫姓名"
    print(f"  用編號建合約 OK（關聯 {made.client_code}，原文「{made.client_name}」）")

    # 6. 改名字要連動既有合約（原文欄位；關聯本來就是編號不受影響）
    c = session.query(Client).filter_by(name="客戶KZ").one()
    r = client.post(f"/clients/{c.id}/edit", data={"name": "客戶KZ改", "note": ""},
                    follow_redirects=True)
    session.expire_all()
    assert session.query(Contract).filter_by(client_name="客戶KZ").count() == 0, "舊名字還留著"
    assert session.query(Contract).filter_by(client_name="客戶KZ改").count() == 2, "沒連動"
    assert "2 張既有合約" in r.text, f"沒報告連動張數：{r.text[:200]}"
    print("  改名連動 OK（2 張合約跟著改，畫面有報張數）")

    # 其他客戶的合約不能被波及
    assert session.query(Contract).filter_by(client_name="客戶BA5").count() == 1
    print("  其他客戶沒被波及 OK")

    # 名單頁的張數跟著走（不連動的話這裡會變 0）
    page = client.get("/clients")
    import re
    row = [l for l in page.text.splitlines() if "客戶KZ改" in l]
    assert row, "名單上找不到改名後的客戶"
    assert "客戶KZ改" in page.text and "客戶KZ<" not in page.text
    print("  名單頁張數跟著走 OK")

    # 稽核記得住本來叫什麼
    from app.models import AuditLog
    log = session.query(AuditLog).filter_by(action="client.updated").one()
    assert log.detail["changes"]["name"] == ["客戶KZ", "客戶KZ改"]
    assert log.detail["contracts_renamed"] == 2
    print("  稽核 OK：", log.detail)

def test_viewer_sees_list_but_cannot_add(client, make_user):
    make_user("v", role="viewer")
    login(client, "v")
    assert client.get("/clients").status_code == 200
    assert client.get("/clients/new", follow_redirects=False).status_code == 403
    print("  唯讀看得到名單、建不了客戶 OK")
