"""拿 Eda 的真實總表跑一次完整匯入。

檔案是 tests/fixtures/w-project-sample.xlsx —— 規格 PDF 第 1 頁載明「姓名、帳號
和單號都是代號，金額是測試數值」，所以它進得了 repo。

這一組釘的是**來源檔的事實**，不是程式的行為：紅利日只有四種樣式、係數只有
20 與 18、天數全是 30、匯率是文字的只有列 86。哪天 Eda 的檔變了，這裡會先炸，
而不是等到報表算出錯的數字才發現。

設計見 docs/superpowers/specs/2026-12-28-W週報表第一段-總表欄位擴充-design.md §5。
"""

from __future__ import annotations

import pathlib

import pytest
from sqlalchemy import func, select

from app.importing.service import apply_mapping, begin_import, commit_import, default_pairs
from app.models import Contract, ContractLots, FieldMapping, ImportError, SourceProfile

SAMPLE = pathlib.Path(__file__).parent / "fixtures" / "w-project-sample.xlsx"

UPLOADER = "robert"
REVIEWER = "wendy"      # 權責分離：確認匯入的必須是另一個人

# 來源欄名 → (內部欄位, transform)。兩個「帳 號」欄由 parser 去歧義成 A／B。
W_MASTER_MAPPING = [
    ("日 期", "trade_date", "date"),
    ("帳 號A", "buy_account", "account_no"),
    ("帳 號B", "sell_account", "account_no"),
    ("姓 名", "client_name", "text"),
    ("金額(US$)", "amount_usd", "money"),
    ("紅利日", "bonus_day", "bonus_day"),
    ("匯率", "fx_rate", "decimal_text"),
    ("日", "rate_coefficient", "decimal"),
    ("天數A", "bonus_days", "int"),
    ("紅利", "bonus", "money"),
    ("0.03", "bonus_3pct", "money"),
    ("3%/3", "bonus_3pct_third", "money"),
    ("進場耗損", "entry_cost", "money"),
    ("小計", "subtotal", "money"),
    ("台幣金額", "amount_twd", "money"),
    ("系統日期", "system_date", "date"),
    ("手數", "lots", "decimal"),
    ("天數B", "lot_days", "int"),
    ("手數小計", "lots_subtotal", "decimal"),
    ("複利入帳日", "compound_date", "date"),
    ("當月複利", "compound_monthly", "decimal"),
    ("複利天數", "compound_days", "int"),
    ("複利手數小計", "compound_lots_subtotal", "decimal"),
    ("附註", "receipt_note", "text"),
    # Z 欄的合約帳號（WV 1392／WI 1043）在第 3 列沒有欄名，parser 給它位置代號
    ("(未命名欄位 26)", "doc_no", "text"),
]


@pytest.fixture
def w_master(session) -> SourceProfile:
    p = SourceProfile(code="w-master", name="W 總表", file_kind="xlsx",
                      sheet_name="總表", header_row=3)
    session.add(p)
    session.flush()
    session.add_all([
        FieldMapping(profile_code=p.code, source_column=src, target_field=target,
                     transform=transform, sort_order=i)
        for i, (src, target, transform) in enumerate(W_MASTER_MAPPING)
    ])
    session.commit()
    session.refresh(p)
    return p


@pytest.fixture
def imported(session, w_master):
    staged = begin_import(session, data=SAMPLE.read_bytes(), filename="W專案-測試.xlsx",
                          profile_code="w-master", actor=UPLOADER)
    pairs, _ = default_pairs(session, staged.batch.profile, staged.columns)
    preview = apply_mapping(session, staged.batch.id, pairs=pairs, actor=UPLOADER)
    commit_import(session, preview.batch.id, actor=REVIEWER, accept_errors=False)
    return preview


# 2026-12-28 發現、2026-12-31 修掉：(買入帳號, 進場日期) 在總表裡不是唯一的。
# 371 個資料列只有 350 個相異身分，13 組重複吃掉 21 列，而那些重複是**不同的
# 錢**：客戶NZ8 (50183, 2026-10-21) 有四列，金額 140000/20000/30000/50000、
# 匯率各不相同、紅利合計 217,992。
#
# uq_contract_identity 拿掉之後（migration e3b7c05a4821），總表一列就是一張
# 合約、匯入改成全量重建。下面這幾條原本掛 xfail，現在是正式的期望值。


def test_every_row_of_the_master_sheet_lands(session, imported):
    assert session.scalar(select(func.count()).select_from(Contract)) == 371


def test_nothing_is_rejected(session, imported):
    """一列都不該是錯誤列 —— 列 86 的 HKD 匯率和 26 列空白係數都是正常資料。"""
    errors = session.scalars(select(ImportError)).all()
    assert [(e.row_number, e.column_name, e.reason) for e in errors] == []


def test_bonus_day_patterns_are_exactly_these_four(session, imported):
    days = session.scalar(
        select(func.count()).select_from(Contract)
        .where(Contract.bonus_day_of_month.is_not(None))
    )
    statuses = dict(session.execute(
        select(Contract.bonus_status, func.count())
        .where(Contract.bonus_status.is_not(None))
        .group_by(Contract.bonus_status)
    ).all())
    assert days == 256
    assert statuses == {"出金": 89, "平倉": 13, "周年(已平倉)": 13}


def test_coefficients_are_only_20_and_18(session, imported):
    """規格說 20、18 或 17，但這份檔裡還沒有 17（X2 註解說 2025/11/4 才降息）。

    17 真的出現時這條會紅 —— 那正是要知道的時候。
    """
    counts = dict(session.execute(
        select(Contract.rate_coefficient, func.count())
        .group_by(Contract.rate_coefficient)
    ).all())
    assert counts == {"20": 166, "18": 179, None: 26}


def test_rows_without_a_coefficient_are_all_closed_out(session, imported):
    """係數空白的 26 列全是平倉／周年(已平倉)，都沒有紅利 —— 不是漏讀。

    「沒有紅利」在檔案裡有兩種寫法：7 列是空白、19 列是數字 0。兩種都要收得
    進來而且都算沒有 —— 只認空白的話，那 19 列會看起來像「紅利是 0 元」與
    「紅利不知道」分不開。

    （21 列全部落地之前這裡只看得到 7 列空白的那一種，所以原本寫的是
    `all(r.bonus is None)`。）
    """
    rows = session.scalars(
        select(Contract).where(Contract.rate_coefficient.is_(None))
    ).all()
    assert len(rows) == 26
    assert {r.bonus_status for r in rows} == {"平倉", "周年(已平倉)"}
    assert all((r.bonus or 0) == 0 for r in rows)
    assert sum(1 for r in rows if r.bonus is None) == 7


def test_bonus_days_are_always_thirty(session, imported):
    assert dict(session.execute(
        select(Contract.bonus_days, func.count()).group_by(Contract.bonus_days)
    ).all()) == {30: 345, None: 26}


def test_only_row_86_has_a_non_numeric_rate(session, imported):
    """那一列的匯率是 'HKD7.83651'，週報表實際用 33.1 算出 24,825。

    進得來、不報錯、原文留著 —— 第②段靠 override_fx_rate 補上 33.1。
    """
    odd = [c for c in session.scalars(select(Contract)).all()
           if c.fx_rate and not c.fx_rate.replace(".", "").isdigit()]
    assert len(odd) == 1
    assert odd[0].fx_rate == "HKD7.83651"
    assert odd[0].buy_account == "50034"
    assert odd[0].override_fx_rate is None       # 匯入絕不自己填覆寫值


def test_contract_numbers_are_collected_but_remarks_are_not(session, imported):
    """合約帳號收得到，備註還收不到。

    兩者在來源檔第 3 列都沒有欄名，但 parser 現在會把「尾端沒欄名卻有資料」的
    欄位留下來並給位置代號，所以對照設定指得到合約帳號那一欄。

    備註不行是另一個原因：它散在 AA／AB／AC 三欄且互不重疊，而一個內部欄位
    只能對到一個來源欄 —— 等 Eda 併成一欄。
    """
    assert session.scalar(
        select(func.count()).select_from(Contract).where(Contract.doc_no.is_not(None))
    ) == 342      # 檔案裡就是 342 個；371 列全部落地之後一個都不會少
    assert session.scalar(
        select(func.count()).select_from(Contract).where(Contract.remark.is_not(None))
    ) == 0


def test_lots_only_exist_for_rows_that_have_them(session, imported):
    """371 列裡只有一部分有手數，複利只有 3 列 —— 不為空資料建空列。"""
    assert session.scalar(select(func.count()).select_from(ContractLots)) < 371
    assert session.scalar(
        select(func.count()).select_from(ContractLots)
        .where(ContractLots.compound_days.is_not(None))
    ) == 3


def test_compound_subtotal_is_days_times_monthly(session, imported):
    """W = U × V。釘住它是因為第③段要自己算這一欄。"""
    from decimal import Decimal

    rows = session.scalars(
        select(ContractLots).where(ContractLots.compound_days.is_not(None))
    ).all()
    for r in rows:
        assert Decimal(r.compound_monthly) * r.compound_days == Decimal(
            r.compound_lots_subtotal
        )
