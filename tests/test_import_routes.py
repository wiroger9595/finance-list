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
