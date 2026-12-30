import re
from app.clients import CODE_ALPHABET, generate_code
from app.models import Client

PASSWORD = "correct-horse-battery"
CODE_RE = re.compile(r"^BKS-[23456789ABCDEFGHJKMNPQRSTVWXYZ]{6}$")

def login(c, u):
    return c.post("/login", data={"username": u, "password": PASSWORD}, follow_redirects=False)

def test_code_format_and_uniqueness(client, make_user, session):
    make_user("fin", role="operator")
    login(client, "fin")

    for name in ("王小明", "王小明", "李美華"):
        r = client.post("/clients", data={"name": name, "note": ""}, follow_redirects=False)
        assert r.status_code == 303, r.text[:200]

    rows = session.query(Client).all()
    codes = [c.code for c in rows]
    assert len(codes) == 3
    assert len(set(codes)) == 3, f"編號撞號了：{codes}"
    for c in codes:
        assert CODE_RE.match(c), f"格式不對：{c}"
    # 易混淆字元不能出現
    for bad in "01OILU":
        assert not any(bad in c[4:] for c in codes), f"編號含易混淆字元 {bad}"
    print("  編號格式與唯一性 OK：", codes)

    # 同名兩位的編號不同 —— 這就是區分他們的東西
    same = [c.code for c in rows if c.name == "王小明"]
    assert len(same) == 2 and same[0] != same[1]
    print(f"  同名兩位各有編號 OK：{same[0]} / {same[1]}")

    # 名單頁顯示編號
    page = client.get("/clients")
    for c in codes:
        assert c in page.text, f"名單頁沒顯示 {c}"
    print("  名單頁顯示編號 OK")

    # 合約下拉：同名的補上編號而不是 #id
    page = client.get("/contracts/new")
    assert same[0] in page.text and "#" not in page.text.split("client_code")[1][:400]
    print("  合約下拉用編號區分同名 OK")

def test_generated_codes_do_not_repeat(session):
    seen = set()
    for _ in range(200):
        code = generate_code(session)
        session.add(Client(name="x", code=code))
        session.flush()
        assert code not in seen
        seen.add(code)
    print(f"  連發 200 組不重複 OK（字元集 {len(CODE_ALPHABET)} 字元）")
