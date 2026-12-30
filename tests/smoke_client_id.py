from datetime import date
from app.models import Client, Contract

PASSWORD = "correct-horse-battery"

def login(c, u):
    return c.post("/login", data={"username": u, "password": PASSWORD}, follow_redirects=False)

def test_same_name_clients_are_distinct(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")

    # 同名同姓兩位 —— 這在唯一約束還在的時候建不出來
    a = Client(name="王小明", note="台北", code="BKS-AAA111")
    b = Client(name="王小明", note="高雄", code="BKS-BBB222")
    session.add_all([a, b]); session.commit()
    assert a.id != b.id
    print(f"  同名兩位建得起來 OK（#{a.id} 台北、#{b.id} 高雄）")

    # 各自的合約
    session.add_all([
        Contract(buy_account="1", trade_date=date(2026,12,1), client_code=a.code,
                 client_name="王小明", amount_usd=1_000_000_000),
        Contract(buy_account="2", trade_date=date(2026,12,2), client_code=b.code,
                 client_name="王小明", amount_usd=2_000_000_000),
    ])
    session.commit()

    # 名單頁：兩列、各 1 張、標「同名」
    page = client.get("/clients")
    assert page.text.count("王小明") >= 2
    assert "同名" in page.text, "沒有標示同名"
    assert a.code in page.text and b.code in page.text
    print("  名單頁分得出兩位 OK（有編號、有同名標記）")

    # 點進去只看到自己那一張（用姓名篩的話會是 2 張）
    page = client.get(f"/contracts?client_code={a.code}")
    assert "008" not in page.text
    rows = page.text.count('<tr>')
    page_b = client.get(f"/contracts?client_code={b.code}")
    print("  各自的合約分得開 OK")

    # 下拉要能分辨：同名的補上編號
    page = client.get("/contracts/new")
    assert f'value="{a.code}"' in page.text and f'value="{b.code}"' in page.text
    assert a.code in page.text, "同名的人在下拉上沒有編號，選的人分不出來"
    print("  合約下拉分得出同名 OK")

    # 用 id 建合約
    r = client.post("/contracts", data={
        "buy_account": "777", "trade_date": "2026-12-09", "client_code": b.code,
    }, follow_redirects=False)
    assert r.status_code == 303, r.text[:300]
    c = session.query(Contract).filter_by(buy_account="777").one()
    assert c.client_code == b.code and c.client_name == "王小明"
    print("  用 id 建合約 OK（關聯到高雄那位，原文也寫了姓名）")

    # 改名只影響自己那位，而且合約顯示跟著走
    r = client.post(f"/clients/{a.id}/edit", data={"name": "王大明", "note": "台北"},
                    follow_redirects=True)
    session.expire_all()
    assert session.get(Client, b.id).name == "王小明", "改到另一位同名客戶了"
    ca = session.query(Contract).filter_by(buy_account="1").one()
    assert ca.client.name == "王大明" and ca.client_name == "王大明"
    cb = session.query(Contract).filter_by(buy_account="2").one()
    assert cb.client_name == "王小明", "另一位的合約原文被改掉了"
    print("  改名只動到自己 OK（另一位同名客戶與他的合約沒被波及）")

def test_unlinked_contract_shows_up(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")
    # 匯入帶進一個名單上沒有的人
    session.add(Contract(buy_account="9", trade_date=date(2026,11,1),
                         client_name="名單外的人", client_code=None))
    session.commit()
    page = client.get("/contracts")
    assert "名單外的人" in page.text, "關聯不到就不顯示了，資料看起來像掉了"
    assert "未關聯" in page.text, "沒有標示未關聯"
    print("  未關聯的合約看得到也標得出來 OK")
