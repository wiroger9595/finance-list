"""匯入時把合約關到客戶，以及帳號—姓名綁定的檢查。

規則來自使用者（2026-12-30）：**一組買入／賣出帳號是跟著姓名開的**，姓名後面
那個英文尾碼（客戶BA／客戶BA2／客戶BA5）就是為了讓它不重複 —— 電腦上的帳號
是照這個名字設的，所以同一個名字不能有兩位。於是：

- 姓名在客戶名單上對得到唯一一位時，匯入可以自己把合約關上去，不必人工點。
- 一組帳號配到兩個姓名一定是檔案打錯，要擋下來讓人去看那幾列。
- 反過來「一個姓名兩組帳號」是合法的：總表的客戶WY3 就是舊帳號平倉換新帳號。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app import clients
from app.importing.service import apply_mapping, begin_import, commit_import, default_pairs
from app.models import Contract, FieldMapping, ImportError, SourceProfile

UPLOADER = "robert"
REVIEWER = "wendy"      # 權責分離：確認匯入的必須是另一個人

HEADER = "日期,買入帳號,賣出帳號,姓名,金額\n"
ONE_ROW = HEADER + "2026-12-21,50062,50063,客戶BA5,2500\n"


@pytest.fixture
def profile(session) -> SourceProfile:
    p = SourceProfile(code="w", name="W 總表", file_kind="csv", header_row=1)
    session.add(p)
    session.flush()
    session.add_all([
        FieldMapping(profile_code=p.code, source_column="日期", target_field="trade_date",
                     transform="date", sort_order=0),
        FieldMapping(profile_code=p.code, source_column="買入帳號", target_field="buy_account",
                     transform="account_no", sort_order=1),
        FieldMapping(profile_code=p.code, source_column="賣出帳號", target_field="sell_account",
                     transform="account_no", sort_order=2),
        FieldMapping(profile_code=p.code, source_column="姓名", target_field="client_name",
                     transform="text", sort_order=3),
        FieldMapping(profile_code=p.code, source_column="金額", target_field="amount_usd",
                     transform="money", sort_order=4),
    ])
    session.commit()
    session.refresh(p)
    return p


def do_import(session, text, filename="w.csv", *, commit=True):
    staged = begin_import(session, data=text.encode("utf-8"), filename=filename,
                          profile_code="w", actor=UPLOADER)
    pairs, _ = default_pairs(session, staged.batch.profile, staged.columns)
    preview = apply_mapping(session, staged.batch.id, pairs=pairs, actor=UPLOADER)
    if commit:
        commit_import(session, preview.batch.id, actor=REVIEWER, accept_errors=True)
    return preview


def add_client(session, name):
    c = clients.create_client(session, name=name, note=None, actor=UPLOADER)
    session.commit()
    return c


# ───────────────────────────────── 自動關聯客戶


def test_name_on_the_list_links_the_contract(session, profile):
    client = add_client(session, "客戶BA5")
    do_import(session, ONE_ROW)

    contract = session.scalars(select(Contract)).one()
    assert contract.client_code == client.code
    # 檔案原文照樣留著 —— 對帳時要拿它跟手上那份 Excel 逐格比
    assert contract.client_name == "客戶BA5"


def test_name_not_on_the_list_comes_in_unlinked(session, profile):
    """名單上沒有這個人不是錯誤。擋下來等於 Eda 新簽一位客戶就卡住整批。"""
    do_import(session, ONE_ROW)

    contract = session.scalars(select(Contract)).one()
    assert contract.client_code is None
    assert contract.client_name == "客戶BA5"


def test_two_people_with_the_same_name_stay_unlinked(session, profile):
    """同名時沒有人能決定是哪一位，猜一個關上去比留空白糟。"""
    add_client(session, "客戶BA5")
    add_client(session, "客戶BA5")
    do_import(session, ONE_ROW)

    assert session.scalars(select(Contract)).one().client_code is None


def test_adding_the_client_later_backfills_on_the_next_import(session, profile):
    """先匯入、後補名單的順序要救得回來。

    那一列是 SEEN（內容一個字都沒變），照「沒勾覆蓋就整列不動」本來不會寫，但
    關聯是從 null 變成有值，不會蓋掉任何東西 —— 不補的話那張合約永遠是未關聯，
    匯入這條路上再也沒有第二次機會（匯入進來的合約在畫面上是唯讀的）。
    """
    do_import(session, ONE_ROW)
    assert session.scalars(select(Contract)).one().client_code is None

    client = add_client(session, "客戶BA5")
    do_import(session, ONE_ROW + "2026-12-22,50065,50066,客戶PY2,5000\n", filename="w2.csv")

    linked = session.scalars(select(Contract).where(Contract.buy_account == "50062")).one()
    assert linked.client_code == client.code


@pytest.mark.xfail(
    reason="每次匯入都照姓名重推 client_code，人工改過的關聯被還原 —— 待 Robert 決議",
    strict=True,
)
def test_a_link_someone_chose_is_never_overwritten(session, profile):
    """人工指定的關聯不是檔案裡的欄位，重匯不得動它。

    與 override_fx_rate 同一個理由：這一欄沒有任何來源檔背書，被重匯寫回去
    之後沒有人會發現。

    現在仍然不成立：匯入改成比對後更新之後（2026-12-31），override_* 那幾欄
    自己就安全了（寫入只動 CONTRACT_COMPARE_FIELDS），但 client_code 不一樣 ——
    它每次都由 clients.codes_by_name 照姓名重推，對得到人就蓋上去，所以在畫面
    上改指到另一位客戶的決定會被還原。

    偵測得出來（client_code 跟姓名推出來的不一致 ⇒ 有人改過），要修就是「對得
    到也不蓋」或「只在原本是空的時候才填」—— 但那是業務決定，等 Robert 定了再動。
    """
    right = add_client(session, "客戶BA5")
    do_import(session, ONE_ROW)

    other = add_client(session, "客戶PY2")
    contract = session.scalars(select(Contract)).one()
    contract.client_code = other.code      # 人在畫面上改成另一位
    session.commit()

    do_import(session, ONE_ROW + "2026-12-22,50065,50066,客戶PY2,5000\n", filename="w2.csv")

    assert session.scalars(
        select(Contract).where(Contract.buy_account == "50062")
    ).one().client_code == other.code
    assert other.code != right.code


# ───────────────────────────────── 帳號—姓名綁定


def test_one_account_with_two_names_is_an_error_row(session, profile):
    """帳號是跟著姓名開的，一組帳號配兩個姓名一定是打錯。

    不擋的話，那張合約的客戶是誰取決於哪一列先寫進去 —— 而兩列都「成功」了。
    """
    rows = HEADER + (
        "2026-12-21,50062,50063,客戶BA5,2500\n"
        "2026-12-22,50062,50063,客戶PY2,5000\n"
    )
    preview = do_import(session, rows, commit=False)

    errors = session.scalars(select(ImportError)).all()
    assert [e.row_number for e in errors] == [2, 3]
    assert "客戶BA5" in errors[0].reason and "客戶PY2" in errors[0].reason
    assert preview.batch.ok_rows == 0


def test_one_name_with_two_accounts_is_fine(session, profile):
    """換帳號是正常的：總表的客戶WY3 舊帳號平倉之後改走新帳號。"""
    rows = HEADER + (
        "2024-12-05,50056,50057,客戶WY3,35000\n"
        "2025-12-11,50349,50350,客戶WY3,50000\n"
    )
    do_import(session, rows)

    assert session.scalars(select(ImportError)).all() == []
    assert session.query(Contract).count() == 2


def test_accounts_that_are_not_consecutive_are_only_a_warning(session, profile):
    """賣出＝買入+1 在手上這份檔 371 列全中，但那是觀察不是規格 —— 報一聲就好。"""
    rows = HEADER + "2026-12-21,50062,50099,客戶BA5,2500\n"
    preview = do_import(session, rows)

    assert preview.odd_account_pairs == 1
    assert session.scalars(select(ImportError)).all() == []
    assert session.query(Contract).count() == 1


# ─── 客戶彙總的金額（非美元列的人工指定）──────────────────────────────

def test_client_totals_use_the_overridden_amount(session):
    """人工指定的美元金額要算進客戶彙總，不然客戶頁與統計頁會對不起來。"""
    from datetime import date

    from app.models import Client

    session.add(Client(code="BKS-AAA111", name="客戶BA5"))
    session.add_all([
        Contract(buy_account="50062", trade_date=date(2026, 12, 21),
                 amount_usd=100_000_000, client_code="BKS-AAA111"),
        # 'HK30' 那種非美元寫法，由人指定成 30 美元
        Contract(buy_account="50064", trade_date=date(2026, 12, 22),
                 amount_usd=None, amount_raw="HK30",
                 override_amount_usd=30_000_000, client_code="BKS-AAA111"),
    ])
    session.commit()

    assert clients.contract_stats(session)["BKS-AAA111"]["amount"] == 130_000_000
