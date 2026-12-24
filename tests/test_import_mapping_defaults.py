"""對照畫面的預設值從哪裡來。

規則：先找這個 profile 上一批 committed 的快照，沒有才退回 profile 的設定。
這樣 Eda 永久改格式時只要修一次，而 profile 一行都不會被寫 —— 「調整只套用
這一批」那條規則保住了，使用者又不用每週重打同樣的東西。
"""

from __future__ import annotations

from sqlalchemy import select

from app.importing.service import apply_mapping, begin_import, commit_import, default_pairs
from app.models import FieldMapping, SourceProfile

UPLOADER = "robert"
REVIEWER = "wendy"
CSV = "客戶信箱,帳號,金額,日期\nalice@example.com,0012345,100.00,2026-04-01\n"
RENAMED = "客戶信箱,帳 號A,金額,日期\nalice@example.com,0012345,100.00,2026-04-01\n"
PAIRS_OK = {"email": "客戶信箱", "buy_account": "帳號",
            "amount_usd": "金額", "trade_date": "日期"}


def _profile(session) -> SourceProfile:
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
    session.refresh(p)
    return p


def _committed_with_renamed_column(session, profile):
    """跑完一次「Eda 改了欄名，使用者在對照畫面改掉」的完整匯入。"""
    staged = begin_import(session, data=RENAMED.encode(), filename="a.csv",
                          profile_code=profile.code, actor=UPLOADER)
    apply_mapping(session, staged.batch.id, pairs={**PAIRS_OK, "buy_account": "帳 號A"},
                  actor=UPLOADER)
    commit_import(session, staged.batch.id, actor=REVIEWER, accept_errors=False)


def test_without_history_the_defaults_come_from_the_profile(session):
    profile = _profile(session)

    pairs, source = default_pairs(session, profile, ["客戶信箱", "帳號", "金額", "日期"])

    assert pairs["buy_account"] == "帳號"
    assert source == "profile"


def test_defaults_come_from_the_last_committed_batch(session):
    """Eda 永久改了欄名，修一次之後下週預設就是對的。"""
    profile = _profile(session)
    _committed_with_renamed_column(session, profile)

    pairs, source = default_pairs(session, profile, ["客戶信箱", "帳 號A", "金額", "日期"])

    assert pairs["buy_account"] == "帳 號A"
    assert source == "last_batch"
    # profile 一行都沒被寫
    mapping = session.scalar(
        select(FieldMapping).where(FieldMapping.target_field == "buy_account")
    )
    assert mapping.source_column == "帳號"


def test_a_remembered_column_missing_from_this_file_defaults_to_unmapped(session):
    """上一批記得的欄名這次不存在 —— 預設成「不匯入」，不是讓畫面壞掉。"""
    profile = _profile(session)
    _committed_with_renamed_column(session, profile)

    pairs, _ = default_pairs(session, profile, ["客戶信箱", "金額", "日期"])

    assert pairs["buy_account"] is None


def test_a_field_added_to_the_profile_later_shows_up_in_the_defaults(session):
    """內部欄位清單來自 profile，不是快照 —— 新增的欄位要看得到。"""
    profile = _profile(session)
    staged = begin_import(session, data=CSV.encode(), filename="a.csv",
                          profile_code=profile.code, actor=UPLOADER)
    apply_mapping(session, staged.batch.id, pairs=dict(PAIRS_OK), actor=UPLOADER)
    commit_import(session, staged.batch.id, actor=REVIEWER, accept_errors=False)

    session.add(FieldMapping(profile_code=profile.code, source_column="小計",
                             target_field="subtotal", transform="money", sort_order=4))
    session.commit()
    session.expire(profile)

    pairs, _ = default_pairs(session, profile, ["客戶信箱", "帳號", "金額", "日期", "小計"])

    assert "subtotal" in pairs
    assert pairs["subtotal"] == "小計"


def test_an_uncommitted_batch_does_not_become_the_default(session):
    """還沒確認匯入的批次不算數 —— 它可能正是對錯了才沒收進去的那一批。"""
    profile = _profile(session)
    staged = begin_import(session, data=RENAMED.encode(), filename="a.csv",
                          profile_code=profile.code, actor=UPLOADER)
    apply_mapping(session, staged.batch.id, pairs={**PAIRS_OK, "buy_account": "帳 號A"},
                  actor=UPLOADER)

    pairs, source = default_pairs(session, profile, ["客戶信箱", "帳號", "金額", "日期"])

    assert source == "profile"
    assert pairs["buy_account"] == "帳號"
