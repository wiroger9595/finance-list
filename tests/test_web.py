from __future__ import annotations

import re

import pytest
from sqlalchemy import select

from app.models import ImportBatch, SourceProfile

CSV_OK = "客戶信箱,金額\nalice@example.com,100.00\nbob@example.com,50.5\n"


@pytest.fixture
def reviewer(make_user):
    """權責分離：上傳的人不能自己確認匯入，所以每條走到 commit 的流程都需要第二個人。"""
    return make_user("wendy", role="reviewer")


def commit_batch(client, batch_id, *, follow_redirects=False, **data):
    """換成審核者登入、按下確認，再換回上傳者。

    走的是權責分離那條正常路徑（上傳者 ≠ 確認者）。系統管理自己確認自己那條
    在 test_admin_commits_their_own_batch_without_a_second_person。
    """
    client.post("/logout")
    login(client, username="wendy")
    response = client.post(
        f"/imports/{batch_id}/commit", data=data, follow_redirects=follow_redirects
    )
    client.post("/logout")
    login(client)
    return response


def login(client, username="robert", password="correct-horse-battery"):
    return client.post(
        "/login", data={"username": username, "password": password}, follow_redirects=False
    )


def test_pages_require_login(client):
    for path in ("/imports", "/mappings"):
        response = client.get(path, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == f"/login?next={path}"


def test_wrong_password_does_not_log_you_in(client, user):
    response = login(client, password="wrong")
    assert response.status_code == 200
    assert "帳號或密碼不正確" in response.text
    assert client.get("/imports", follow_redirects=False).status_code == 303


def test_login_then_reach_the_imports_page(client, user):
    assert login(client).status_code == 303
    response = client.get("/imports")
    assert response.status_code == 200
    assert "匯入紀錄" in response.text


def test_login_failure_is_audited(client, user, session):
    from app.models import AuditLog

    login(client, password="wrong")
    log = session.scalar(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
    assert log is not None and log.actor == "robert"


@pytest.mark.parametrize("hostile", ["//evil.example/x", "https://evil.example"])
def test_next_parameter_cannot_send_you_off_site(client, user, hostile):
    response = client.post(
        "/login",
        data={"username": "robert", "password": "correct-horse-battery", "next": hostile},
        follow_redirects=False,
    )
    assert response.headers["location"] == "/"


def test_logout_clears_the_session(client, user):
    login(client)
    client.post("/logout", follow_redirects=False)
    assert client.get("/imports", follow_redirects=False).status_code == 303


def make_profile(client, code, fields, *, name="測試格式",
                 file_kind="csv", **extra):
    """建一個來源格式與它的欄位對照。

    fields 是 (來源欄名, 內部欄位, transform) 或多帶一個 required 的序列。
    """
    client.post(
        "/mappings",
        data={"code": code, "name": name, "file_kind": file_kind,
              "header_row": 1, **extra},
        follow_redirects=False,
    )
    for field in fields:
        source, target, transform = field[:3]
        data = {"source_column": source, "target_field": target, "transform": transform}
        if len(field) > 3 and field[3]:
            data["required"] = "1"
        client.post(f"/mappings/{code}/fields", data=data, follow_redirects=False)


SELECT_RE = re.compile(r'<select name="pair_([^"]+)">(.*?)</select>', re.S)
SELECTED_RE = re.compile(r'<option value="([^"]*)" selected>')


def confirm_default_mapping(client, location):
    """照對照頁上已經選好的預設值送出。

    刻意從畫面抓而不是直接算 —— 走 HTTP 的測試要驗的就是「預設值真的被
    render 成 selected」，順手一起驗了。
    """
    page = client.get(location).text
    data = {}
    for target_field, body in SELECT_RE.findall(page):
        chosen = SELECTED_RE.search(body)
        data[f"pair_{target_field}"] = chosen.group(1) if chosen else ""
    return client.post(location, data=data, follow_redirects=False)


def upload_to(client, code, text, filename):
    """上傳，並且在落到對照頁時照預設值通過那一關。

    對照閘門是每次匯入必經的，但這個檔案裡多數測試要驗的是閘門之後的事；
    要驗閘門本身的在 tests/test_import_routes.py。
    """
    response = client.post(
        "/imports",
        data={"profile_code": code},
        files={"file": (filename, text.encode("utf-8"), "text/csv")},
        follow_redirects=False,
    )
    location = response.headers.get("location", "")
    if location.endswith("/mapping"):
        return confirm_default_mapping(client, location)
    return response


EDA_FIELDS = (("客戶信箱", "email", "email", True), ("金額", "amount", "money", True))


def setup_profile(client):
    make_profile(client, "eda_daily", EDA_FIELDS, name="Eda 日檔")


def upload(client, text=CSV_OK, filename="eda.csv"):
    return upload_to(client, "eda_daily", text, filename)


def test_full_flow_from_mapping_to_committed_import(client, user, session, reviewer):
    login(client)
    setup_profile(client)

    profile = session.get(SourceProfile, "eda_daily")
    assert [m.target_field for m in profile.mappings] == ["email", "amount"]

    response = upload(client)
    assert response.status_code == 303
    batch_url = response.headers["location"]

    preview = client.get(batch_url)
    assert "待確認" in preview.text
    assert "alice@example.com" in preview.text
    assert "100.00" in preview.text  # 金額還原成 USD，不是 100000000

    batch_id = int(batch_url.rsplit("/", 1)[1])
    committed = commit_batch(client, batch_id, follow_redirects=True)
    assert "已匯入" in committed.text
    assert session.get(ImportBatch, batch_id).status == "committed"


def test_admin_commits_their_own_batch_without_a_second_person(client, user, session):
    """一人公司的常態路徑：上傳的系統管理自己按確認。

    刻意不帶 reviewer fixture —— 這條路徑存在的意義就是沒有第二個人。
    """
    login(client)
    setup_profile(client)
    batch_url = upload(client).headers["location"]
    batch_id = int(batch_url.rsplit("/", 1)[1])

    response = client.post(f"/imports/{batch_id}/commit", follow_redirects=True)
    assert "已匯入" in response.text
    assert session.get(ImportBatch, batch_id).status == "committed"


def test_uploading_the_same_file_again_is_refused_with_a_message(client, user, reviewer):
    login(client)
    setup_profile(client)
    batch_url = upload(client).headers["location"]
    batch_id = int(batch_url.rsplit("/", 1)[1])
    commit_batch(client, batch_id)

    response = upload(client, filename="eda-重寄.csv")
    assert response.headers["location"] == "/imports"
    # 訊息現在會點名是哪個來源格式重複（同檔不同 profile 不算重複）
    assert "匯入過了" in client.get("/imports").text


def test_upload_without_mappings_is_refused(client, user):
    login(client)
    client.post(
        "/mappings",
        data={"code": "eda_daily", "name": "Eda 日檔", "file_kind": "csv", "header_row": 1},
        follow_redirects=False,
    )
    upload(client)
    assert "還沒有欄位對照設定" in client.get("/imports").text


def test_file_missing_a_mapped_column_lands_on_the_mapping_page(client, user, session):
    """欄名對不上不再整批拒絕 —— 那是對照畫面要解決的事。

    缺的那一欄在畫面上預設成「不匯入」，使用者可以當場指到別欄，或是確認
    它這次真的沒有、讓它進來是空值。
    """
    login(client)
    setup_profile(client)
    response = client.post(
        "/imports",
        data={"profile_code": "eda_daily"},
        files={"file": ("eda.csv", "客戶信箱\nalice@example.com\n".encode("utf-8"), "text/csv")},
        follow_redirects=False,
    )

    location = response.headers["location"]
    assert location.endswith("/mapping")
    page = client.get(location).text
    assert "沒有對到來源" in page and "amount" in page


def test_times_are_shown_in_local_timezone_not_utc(client, user, session, monkeypatch):
    from datetime import datetime

    from app.config import get_settings
    from app.models import ImportBatch

    monkeypatch.setenv("FL_DISPLAY_TIMEZONE", "Asia/Taipei")
    get_settings.cache_clear()

    login(client)
    setup_profile(client)
    batch_id = int(upload(client).headers["location"].rsplit("/", 1)[1])
    # DB 存 UTC；台北是 UTC+8，畫面上應該看到 10:05 而不是 02:05
    session.get(ImportBatch, batch_id).uploaded_at = datetime(2026, 12, 21, 2, 5)
    session.commit()

    page = client.get(f"/imports/{batch_id}").text
    assert "2026-12-21 10:05" in page


CONTRACT_CSV = (
    "帳號,日期,姓名,金額\n"
    "22168,2026-12-21,素,100.00\n"
    "22501,2026-11-13,憶3,200.00\n"
)
CONTRACT_CSV_WEEK_TWO = CONTRACT_CSV + "22588,2026-11-14,張宜,300.00\n"


CONTRACT_FIELDS = (
    ("帳號", "buy_account", "account_no"),
    ("日期", "trade_date", "date"),
    ("姓名", "client_name", "text"),
    ("金額", "amount_usd", "money"),
)


def setup_contract_profile(client):
    make_profile(client, "w-test", CONTRACT_FIELDS, name="W 測試")


def upload_contract(client, text=CONTRACT_CSV, filename="w.csv"):
    return upload_to(client, "w-test", text, filename)


def commit_at(client, batch_url, **data):
    batch_id = int(batch_url.rsplit("/", 1)[1])
    commit_batch(client, batch_id, **data)
    return batch_id


def test_preview_says_what_the_import_will_do(client, user, reviewer):
    """預覽頁要講「拿這批比對更新現有幾列」。

    逐列到底是新增還是更新，要等 commit 當下用同一組身分鍵算才準 —— 預覽
    到 commit 之間現有資料可能已經被別批改過，所以這裡只講總量。
    """
    login(client)
    setup_contract_profile(client)
    commit_at(client, upload_contract(client).headers["location"])

    url = upload_contract(client, CONTRACT_CSV_WEEK_TWO, "w2.csv").headers["location"]
    page = client.get(url).text
    assert "比對更新" in page
    assert "現有的 2 列" in page
    assert "這批的 3 列" in page
    assert 'name="overwrite"' not in page


def test_reimport_rebuilds_with_the_new_values(client, user, session, reviewer):
    """改過的值重匯就生效，畫面上不必勾任何東西。

    2026-12-31 之前這裡是兩條：沒勾就保留舊值、勾了才覆蓋。那套勾選框隨著
    全量重建一起退場了（見 importing/writing.write_records）。
    """
    from app.models import Contract

    login(client)
    setup_contract_profile(client)
    commit_at(client, upload_contract(client).headers["location"])

    changed = CONTRACT_CSV.replace("100.00", "999.00")
    url = upload_contract(client, changed, "w-changed2.csv").headers["location"]
    batch_id = int(url.rsplit("/", 1)[1])
    response = commit_batch(client, batch_id, follow_redirects=True)

    assert "已匯入" in response.text
    amounts = {c.amount_usd for c in session.query(Contract).all()}
    assert 999_000_000 in amounts
    assert 100_000_000 not in amounts


def test_committed_batch_shows_what_it_actually_took(client, user, reviewer):
    """已匯入的批次要顯示 commit 當下真正寫進去的計數，不是現在重算的結果。

    **reviewer 這個 fixture 是 2026-12-31 補的。** 原本沒帶，commit_batch 用一個
    不存在的 wendy 登入、確認其實失敗了，批次一直停在 parsed —— 而當時 parsed
    與 committed 兩個分支都印「新增 N 列」，所以測試照樣綠。這條測的東西從來
    沒被執行過。
    """
    login(client)
    setup_contract_profile(client)
    url = upload_contract(client).headers["location"]
    batch_id = int(url.rsplit("/", 1)[1])
    commit_batch(client, batch_id)

    page = client.get(url)
    assert "新增 2 列" in page.text


def test_the_import_counts_cover_rows_beyond_the_display_limit(
    client, user, monkeypatch, reviewer
):
    """畫面只畫得出前幾列，但「會寫入幾列」講的是整批。

    2026-12-31 之前這裡測的是「衝突列超出上限就勾不到，要講出來」。勾選框
    退場了，但「數字涵蓋整批、不只畫得出來的那幾列」這條規矩還在 ——
    錯的話審核的人會以為這批只有一列。
    """
    login(client)
    setup_contract_profile(client)
    commit_at(client, upload_contract(client).headers["location"])

    monkeypatch.setattr("app.routes.imports.PREVIEW_DISPLAY_LIMIT", 1)
    changed = CONTRACT_CSV.replace("100.00", "999.00").replace("200.00", "888.00")
    page = client.get(upload_contract(client, changed, "w-many.csv").headers["location"]).text
    assert "這批的 2 列" in page
    assert "只顯示前 1 列" in page


def test_profile_settings_can_be_edited(client, user, session):
    """notes 原本是死欄位（沒有任何地方讀寫），名稱也改不了 ——
    設錯只能刪掉重建，而它一旦有匯入批次就刪不掉。"""
    login(client)
    make_profile(client, "w-edit", CONTRACT_FIELDS, name="原名")
    client.post(
        "/mappings/w-edit/settings",
        data={"name": "新名", "notes": "表名每期都變，用位置 -1", "is_active": "1"},
        follow_redirects=False,
    )
    session.expire_all()
    p = session.get(SourceProfile, "w-edit")
    assert (p.name, p.notes) == ("新名", "表名每期都變，用位置 -1")


def test_profile_can_be_deactivated(client, user, session):
    login(client)
    make_profile(client, "w-off", CONTRACT_FIELDS)
    client.post("/mappings/w-off/settings",
                data={"name": "測試格式", "notes": ""},
                follow_redirects=False)
    session.expire_all()
    assert session.get(SourceProfile, "w-off").is_active is False
    # 停用的格式不該再出現在上傳的下拉選單裡
    assert "w-off" not in client.get("/imports").text


def test_notes_are_shown_on_the_profile_page(client, user, session):
    login(client)
    make_profile(client, "w-note", CONTRACT_FIELDS)
    client.post("/mappings/w-note/settings",
                data={"name": "x", "notes": "標題在第 3 列", "is_active": "1"},
                follow_redirects=False)
    assert "標題在第 3 列" in client.get("/mappings/w-note").text


def test_login_page_tells_you_what_to_do_when_you_forget(client):
    """沒有自助重設，所以登入頁至少要講清楚該找誰 —— 不然使用者就卡在那裡。"""
    page = client.get("/login").text

    assert "忘記密碼" in page
    assert "系統管理員" in page


def test_login_page_does_not_name_the_administrators(client, make_user):
    """誰都打得開這頁，列出管理員等於送一份「該攻擊誰」的名單。"""
    make_user("adam", role="admin")
    page = client.get("/login").text

    assert "adam" not in page
    assert "Adam" not in page
