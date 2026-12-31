"""匯入的對照閘門走得通。

這裡只測流程接得起來；權限有沒有掛由 tests/test_rbac_routes.py 的覆蓋率
測試自動盯著，不在這裡重複。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import func, select

from app.importing.service import sha256_of
from app.models import FieldMapping, ImportBatch, SourceProfile
from tests.conftest import PASSWORD

CSV = "客戶信箱,帳號,金額,日期\nalice@example.com,0012345,100.00,2026-04-01\n"


@pytest.fixture
def profile(session) -> SourceProfile:
    p = SourceProfile(code="eda_daily", name="Eda 日檔", file_kind="csv", header_row=1)
    session.add(p)
    session.flush()
    session.add_all([
        FieldMapping(profile_code=p.code, source_column="客戶信箱", target_field="email",
                     transform="email", sort_order=0),
        FieldMapping(profile_code=p.code, source_column="帳號", target_field="buy_account",
                     transform="account_no", sort_order=1),
        FieldMapping(profile_code=p.code, source_column="金額", target_field="amount_usd",
                     transform="money", sort_order=2),
        FieldMapping(profile_code=p.code, source_column="日期", target_field="trade_date",
                     transform="date", sort_order=3),
    ])
    session.commit()
    return p


@pytest.fixture
def logged_in(client, make_user):
    make_user("robert", role="admin")
    client.post("/login", data={"username": "robert", "password": PASSWORD})
    return client


def _upload(client, body=CSV):
    return client.post(
        "/imports",
        data={"profile_code": "eda_daily"},
        files={"file": ("eda.csv", body.encode("utf-8"), "text/csv")},
        follow_redirects=False,
    )


def _confirm(client, batch_id, **overrides):
    data = {"pair_email": "客戶信箱", "pair_buy_account": "帳號",
            "pair_amount_usd": "金額", "pair_trade_date": "日期"}
    data.update(overrides)
    return client.post(f"/imports/{batch_id}/mapping", data=data, follow_redirects=False)


def test_upload_goes_to_the_mapping_page_not_the_preview(logged_in, profile, session):
    response = _upload(logged_in)

    batch = session.scalars(select(ImportBatch)).one()
    assert response.status_code == 303
    assert response.headers["location"] == f"/imports/{batch.id}/mapping"


def test_mapping_page_shows_the_columns_the_file_actually_has(logged_in, profile, session):
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()

    page = logged_in.get(f"/imports/{batch.id}/mapping")

    assert page.status_code == 200
    assert "客戶信箱" in page.text
    assert "buy_account" in page.text


def test_confirming_the_mapping_goes_to_the_preview(logged_in, profile, session):
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()

    response = _confirm(logged_in, batch.id)

    assert response.status_code == 303
    assert response.headers["location"] == f"/imports/{batch.id}"
    assert session.get(ImportBatch, batch.id).status == "parsed"


def test_a_rejected_mapping_comes_back_to_the_mapping_page(logged_in, profile, session):
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()

    response = _confirm(logged_in, batch.id, pair_buy_account="")

    assert response.headers["location"] == f"/imports/{batch.id}/mapping"
    assert session.get(ImportBatch, batch.id).status == "awaiting_mapping"


def test_awaiting_mapping_batch_shows_on_the_list(logged_in, profile, session):
    _upload(logged_in)

    page = logged_in.get("/imports")

    assert "待對照" in page.text


def test_preview_uses_the_batch_snapshot_not_the_current_profile(
    logged_in, profile, session
):
    """profile 之後被改，已解析批次的預覽頁顯示的仍是當時的欄位。"""
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()
    _confirm(logged_in, batch.id)

    mapping = session.scalar(
        select(FieldMapping).where(FieldMapping.target_field == "email")
    )
    mapping.display_name = "改過的顯示名稱"
    session.commit()

    page = logged_in.get(f"/imports/{batch.id}")

    assert "改過的顯示名稱" not in page.text


def test_preview_of_a_batch_without_a_snapshot_still_renders(
    logged_in, profile, session
):
    """這道閘門之前的 committed 批次沒有快照，開預覽頁不能 500。"""
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()
    _confirm(logged_in, batch.id)
    batch = session.get(ImportBatch, batch.id)
    batch.mapping_snapshot = None
    session.commit()

    page = logged_in.get(f"/imports/{batch.id}")

    assert page.status_code == 200
    assert "buy_account" in page.text or "帳號" in page.text


def test_awaiting_mapping_batch_has_a_way_out_of_its_detail_page(
    logged_in, profile, session
):
    """從列表按上一頁、或打舊網址都會走到這頁，不能是死路。

    這批還沒對照，所以沒有「確認匯入」可按；但要看得懂現在是什麼狀態，
    而且要回得去對照頁、或是直接丟掉。
    """
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()

    page = logged_in.get(f"/imports/{batch.id}")

    assert page.status_code == 200
    assert "待對照" in page.text
    # 代號當 CSS class 是刻意的（跟列表頁一致），但不能當成文字顯示出來
    assert ">awaiting_mapping<" not in page.text, "狀態代號不該流到畫面上"
    assert f"/imports/{batch.id}/mapping" in page.text, "要回得去對照頁"
    assert "丟棄這批" in page.text


def test_the_preview_says_it_will_update(logged_in, profile, session):
    """預覽頁要講的是「拿這批比對更新現有幾列」。

    2026-12-31 之前它講「新增／已收過／衝突」還附一欄勾選框，而 commit 其實
    不逐列問 —— 畫面讓審核的人以為沒勾的列會保留舊資料，比沒改還危險。
    """
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch).order_by(ImportBatch.id.desc())).first()
    _confirm(logged_in, batch.id)

    page = logged_in.get(f"/imports/{batch.id}").text
    assert "比對更新" in page, "沒講這批會做什麼"
    assert 'name="overwrite"' not in page, "勾選框還在，但它已經沒有作用了"
    assert "衝突" not in page
    assert "已收過" not in page


def test_committing_an_unmapped_batch_says_so_in_chinese(logged_in, profile, session):
    _upload(logged_in)
    batch = session.scalars(select(ImportBatch)).one()

    logged_in.post(f"/imports/{batch.id}/commit", follow_redirects=False)
    page = logged_in.get(f"/imports/{batch.id}")

    assert "還沒確認欄位對照" in page.text
    assert ">awaiting_mapping<" not in page.text


def test_the_mapping_page_needs_the_upload_permission(client, make_user, profile, session):
    """spec 點名的那條：沒有 import.upload 的人拿不到對照頁。

    test_rbac_routes.py 的覆蓋率測試只數「有幾條路由掛了權限」，不驗掛的是
    哪一個 —— 掛成 import.view 也會過。這裡釘住的是「唯讀的人進不來」。
    """
    make_user("vera", role="viewer")
    client.post("/login", data={"username": "vera", "password": PASSWORD})

    assert client.get("/imports/999/mapping", follow_redirects=False).status_code == 403
    assert client.post("/imports/999/mapping", data={},
                       follow_redirects=False).status_code == 403


def test_reuploading_an_already_imported_file_is_ignored_not_an_error(
    logged_in, profile, session
):
    """重傳同一份檔不是操作錯誤。

    防線不動（不建新批次），但紅字會讓人以為自己做錯了什麼 —— 每週拿到的
    檔案本來就可能跟上週同一份，那是「不用做」而不是「出事了」。
    """
    body = CSV.encode("utf-8")
    session.add(
        ImportBatch(
            filename="eda.csv",
            file_sha256=sha256_of(body),
            file_size=len(body),
            profile_code="eda_daily",
            status="committed",
            uploaded_by="eda",
            committed_by="robert",
            committed_at=datetime(2026, 12, 24, 7, 57),
        )
    )
    session.commit()

    assert _upload(logged_in).headers["location"] == "/imports"
    page = logged_in.get("/imports").text
    assert "已略過" in page
    assert 'class="flash error"' not in page
    # 防線還在：沒有因為放寬訊息就多建一個批次
    assert session.scalar(select(func.count(ImportBatch.id))) == 1


# --- 作廢已匯入的批次，讓同一個檔能用修好的對照重匯 ---


def _committed_batch(session, body=CSV.encode("utf-8")) -> ImportBatch:
    batch = ImportBatch(
        filename="eda.csv",
        file_sha256=sha256_of(body),
        file_size=len(body),
        profile_code="eda_daily",
        status="committed",
        uploaded_by="eda",
        committed_by="wendy",
        committed_at=datetime(2026, 12, 24, 7, 57),
    )
    session.add(batch)
    session.commit()
    return batch


def test_an_imported_batch_offers_a_way_to_void_it(logged_in, profile, session):
    batch = _committed_batch(session)
    page = logged_in.get(f"/imports/{batch.id}").text
    assert f'action="/imports/{batch.id}/void"' in page
    # 按下去會發生什麼要寫在按鈕旁邊，不是按完才知道
    assert "已經寫進去的資料不會還原" in page


def test_voiding_lets_the_same_file_be_uploaded_again(logged_in, profile, session):
    batch = _committed_batch(session)
    assert _upload(logged_in).headers["location"] == "/imports"   # 先擋下

    logged_in.post(f"/imports/{batch.id}/void",
                   data={"reason": "對照漏了係數"}, follow_redirects=False)
    session.expire_all()
    assert session.get(ImportBatch, batch.id).status == "voided"

    assert _upload(logged_in).headers["location"] != "/imports"
    assert session.scalar(select(func.count(ImportBatch.id))) == 2


def test_voiding_without_a_reason_comes_back_with_the_message(logged_in, profile, session):
    batch = _committed_batch(session)
    logged_in.post(f"/imports/{batch.id}/void", data={"reason": ""},
                   follow_redirects=False)
    session.expire_all()
    assert session.get(ImportBatch, batch.id).status == "committed"
    assert "作廢原因" in logged_in.get(f"/imports/{batch.id}").text


def test_the_void_button_is_hidden_from_roles_that_cannot_use_it(
    client, make_user, profile, session
):
    """財務操作看得到批次，但作廢是審核主管的事（見 permissions.ROLE_PERMS）。"""
    batch = _committed_batch(session)
    make_user("ops", role="operator")
    client.post("/login", data={"username": "ops", "password": PASSWORD})
    page = client.get(f"/imports/{batch.id}")
    assert page.status_code == 200
    assert f'action="/imports/{batch.id}/void"' not in page.text


# --- 拆欄位的 transform（紅利日 → 號數 + 狀態）在預覽頁看得見 ---

CSV_WITH_BONUS_DAY = (
    "客戶信箱,帳號,金額,日期,紅利日\n"
    "alice@example.com,0012345,100.00,2026-04-01,每月 02 號\n"
    "bob@example.com,0012346,50.5,2026-04-02,出金\n"
)


@pytest.fixture
def profile_with_bonus_day(session, profile):
    session.add(
        FieldMapping(profile_code=profile.code, source_column="紅利日",
                     target_field="bonus_day", transform="bonus_day",
                     display_name="紅利日", sort_order=4)
    )
    session.commit()
    return profile


def _stage_bonus_day(client, session):
    _upload(client, CSV_WITH_BONUS_DAY)
    batch = session.scalars(select(ImportBatch)).one()
    _confirm(client, batch.id, pair_bonus_day="紅利日")
    return batch.id


def test_preview_shows_the_values_a_split_transform_produced(
    logged_in, profile_with_bonus_day, session
):
    """紅利日拆成號數與狀態兩欄，預覽頁得畫出那兩欄的值。

    審核者是另一個人，按下確認前就只有這張表可以看。拿 target_field
    （bonus_day）當 key 去取值的話 normalized 裡根本沒有這個鍵，每一列都會畫成
    「—」，看起來像來源是空的 —— 正是 map_row 那段註解說要避免的誤導。
    """
    batch_id = _stage_bonus_day(logged_in, session)

    page = logged_in.get(f"/imports/{batch_id}")

    assert "出金" in page.text, "紅利日的狀態沒有出現在預覽表裡"


def test_preview_heading_names_both_halves_of_a_split_field(
    logged_in, profile_with_bonus_day, session
):
    """兩欄要分得出哪欄是號數、哪欄是狀態，不能兩個表頭都叫「紅利日」。"""
    batch_id = _stage_bonus_day(logged_in, session)

    page = logged_in.get(f"/imports/{batch_id}")

    assert "紅利日（號數）" in page.text
    assert "紅利日（狀態）" in page.text


# ─── 寬容過的值要講出來（spec 2026-12-28 §4）──────────────────────────────

RATE_CSV = (
    "客戶信箱,帳號,金額,日期,匯率\n"
    "alice@example.com,0012345,100.00,2026-04-01,33.1\n"
    "bob@example.com,0012346,200.00,2026-04-02,HKD7.83651\n"
)


@pytest.fixture
def profile_with_rate(session, profile) -> SourceProfile:
    session.add(FieldMapping(profile_code=profile.code, source_column="匯率",
                             target_field="fx_rate", transform="decimal_text",
                             display_name="匯率", sort_order=4))
    session.commit()
    return profile


def _stage(client, session, body):
    client.post("/imports", data={"profile_code": "eda_daily"},
                files={"file": ("eda.csv", body.encode("utf-8"), "text/csv")},
                follow_redirects=False)
    batch = session.scalars(select(ImportBatch).order_by(ImportBatch.id.desc())).first()
    _confirm(client, batch.id, pair_fx_rate="匯率")
    return batch


def test_preview_names_the_rows_whose_value_was_not_a_number(logged_in, profile_with_rate,
                                                             session):
    """decimal_text 讓非數字進得來，但不能讓它安靜地進來。

    總表列 86 的 'HKD7.83651' 就是這種列 —— 算報表時會被擋住不發，所以審核者
    按確認之前就該知道有幾列是這樣、是哪幾列。
    """
    batch = _stage(logged_in, session, RATE_CSV)
    page = logged_in.get(f"/imports/{batch.id}")

    assert "HKD7.83651" in page.text
    assert "匯率" in page.text
    assert "第 3 列" in page.text          # 標題在第 1 列，所以那一筆是第 3 列


def test_preview_says_nothing_when_every_value_parsed(logged_in, profile_with_rate, session):
    body = RATE_CSV.replace("HKD7.83651", "31.25")
    batch = _stage(logged_in, session, body)
    page = logged_in.get(f"/imports/{batch.id}")

    assert "不是數字" not in page.text


def test_tolerated_values_are_not_error_rows(logged_in, profile_with_rate, session):
    """標示而不是擋 —— 這一列照收。"""
    from app.models import ImportError as ImportErrorRow

    batch = _stage(logged_in, session, RATE_CSV)
    assert session.scalar(
        select(func.count()).select_from(ImportErrorRow)
        .where(ImportErrorRow.batch_id == batch.id)
    ) == 0


# ─── 非美元金額也要在確認前講出來 ────────────────────────────────────

AMOUNT_CSV = (
    "客戶信箱,帳號,金額,日期\n"
    "alice@example.com,0012345,100.00,2026-04-01\n"
    "bob@example.com,0012346,HK30,2026-04-02\n"
)


@pytest.fixture
def profile_money_text(session, profile) -> SourceProfile:
    mapping = session.scalar(
        select(FieldMapping).where(FieldMapping.target_field == "amount_usd")
    )
    mapping.transform = "money_text"
    mapping.display_name = "金額"
    session.commit()
    return profile


def test_preview_names_the_rows_whose_amount_is_not_usd(logged_in, profile_money_text,
                                                        session):
    """'HK30' 照收，但審核者按確認之前要知道那一列還沒定價。"""
    logged_in.post("/imports", data={"profile_code": "eda_daily"},
                   files={"file": ("eda.csv", AMOUNT_CSV.encode("utf-8"), "text/csv")},
                   follow_redirects=False)
    batch = session.scalars(select(ImportBatch).order_by(ImportBatch.id.desc())).first()
    _confirm(batch_client := logged_in, batch.id)
    page = batch_client.get(f"/imports/{batch.id}")

    assert "HK30" in page.text
    assert "第 3 列" in page.text
