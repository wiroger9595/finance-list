import re
PASSWORD = "correct-horse-battery"

def login(client, u):
    return client.post("/login", data={"username": u, "password": PASSWORD},
                       follow_redirects=False)

def test_show(client, make_user):
    for role in ("admin", "operator", "reviewer"):
        make_user(f"u_{role}", role=role)
        login(client, f"u_{role}")
        page = client.get("/contracts")
        has_btn = "手動新增合約" in page.text
        print(f"  {role:9} 狀態={page.status_code} 看得到新增按鈕={has_btn}")
        if role == "admin":
            for line in page.text.splitlines():
                if "contracts/new" in line:
                    print("     >", line.strip())
        client.post("/logout")
