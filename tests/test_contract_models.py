from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import BonusPeriod, Contract, ContractLots, ImportBatch, SourceProfile


@pytest.fixture
def batch(session) -> ImportBatch:
    """bonus_period.batch_id 是 NOT NULL FK —— 期間發放一定來自某一批匯入。"""
    session.add(SourceProfile(code="w", name="W", file_kind="xlsm", header_row=1))
    # 先落地：兩者之間沒有 ORM relationship，只有 FK 欄位，同一個 flush 裡的
    # 插入順序不保證，會隨測試順序撞 FOREIGN KEY constraint
    session.flush()
    b = ImportBatch(filename="w.xlsm", file_sha256="x" * 64, file_size=1,
                    profile_code="w", status="parsed", uploaded_by="robert")
    session.add(b)
    session.commit()
    return b


def _contract(session, account="22168", trade_date=date(2026, 12, 21)):
    c = Contract(
        buy_account=account, trade_date=trade_date, sell_account="22169",
        client_name="素", amount_usd=-100_000_000_000, fx_rate="32.19",
        bonus_status="出金",
    )
    session.add(c)
    session.commit()
    return c


def test_same_account_different_date_are_different_contracts(session):
    _contract(session, trade_date=date(2026, 11, 26))
    _contract(session, trade_date=date(2026, 11, 19))
    assert session.query(Contract).count() == 2


def test_同帳號同日可以有多張合約(session):
    """總表一列就是一張合約（使用者，2026-12-31）。

    同一天多筆進場、以及入金列與出金列共用 (買入帳號, 進場日)，都是 Eda 檔案
    裡真實存在的資料。uq_contract_identity 把 372 列的總表擋成 350 張，21 列
    靜靜消失 —— 身分改由自增的 contract.id 承擔，那條約束不該再存在。
    """
    _contract(session)
    _contract(session)
    assert session.query(Contract).count() == 2


def test_same_contract_same_period_violates_unique(session, batch):
    c = _contract(session)
    session.add(BonusPeriod(contract_id=c.id, period_start=date(2026, 12, 12),
                            period_end=date(2026, 12, 18), bonus=19_044_000_000, batch_id=batch.id))
    session.commit()
    session.add(BonusPeriod(contract_id=c.id, period_start=date(2026, 12, 12),
                            period_end=date(2026, 12, 18), bonus=19_044_000_000, batch_id=batch.id))
    with pytest.raises(IntegrityError):
        session.commit()


def test_conditional_money_columns_are_nullable(session, batch):
    c = _contract(session)
    # 0.03 / 3%/3 / 進場耗損 條件不成立時來源就是空白，不能是必填
    session.add(BonusPeriod(contract_id=c.id, period_start=date(2026, 12, 12),
                            period_end=date(2026, 12, 18), bonus=1, bonus_7day=None,
                            bonus_3pct=None, entry_cost=None, subtotal=1, mt_debit=None,
                            batch_id=batch.id))
    session.commit()
    assert session.query(BonusPeriod).one().bonus_7day is None


def test_batch_remembers_the_mapping_it_was_read_with(session):
    """快照是獨立的一份，不是指向 field_mapping —— profile 之後怎麼改都不該動到它。"""
    from app.models import ImportBatch, SourceProfile

    session.add(SourceProfile(code="p", name="p", file_kind="csv"))
    session.flush()
    batch = ImportBatch(
        filename="eda.csv", file_sha256="a" * 64, file_size=10,
        profile_code="p", status="awaiting_mapping", uploaded_by="robert",
        mapping_snapshot=[
            {"target_field": "buy_account", "source_column": "帳 號A",
             "transform": "account_no", "required": False, "display_name": "買入帳號"}
        ],
    )
    session.add(batch)
    session.commit()
    session.expire_all()

    reloaded = session.get(ImportBatch, batch.id)
    assert reloaded.mapping_snapshot[0]["source_column"] == "帳 號A"


def test_batch_without_a_snapshot_is_valid(session):
    """既有的 committed 批次沒有快照，載入時不能炸。"""
    from app.models import ImportBatch, SourceProfile

    session.add(SourceProfile(code="p", name="p", file_kind="csv"))
    session.flush()
    batch = ImportBatch(
        filename="old.csv", file_sha256="b" * 64, file_size=10,
        profile_code="p", status="committed", uploaded_by="robert",
    )
    session.add(batch)
    session.commit()
    assert session.get(ImportBatch, batch.id).mapping_snapshot is None


# ─── 總表欄位擴充（spec 2026-12-28 §1）────────────────────────────────────

def test_contract_holds_every_imported_column(session):
    """Eda 的總表一列，22 個業務欄位都要進得去。"""
    c = Contract(
        buy_account="50034", trade_date=date(2026, 6, 12), sell_account="50035",
        client_name="客戶ZZ6", amount_usd=25_000_000_000,
        bonus_day_of_month=13, bonus_status=None,
        fx_rate="HKD7.83651", rate_coefficient="20", bonus_days=30,
        receipt_note="月領",
        bonus=None, bonus_3pct=None, bonus_3pct_third=None, entry_cost=None,
        subtotal=0, amount_twd=0,
        doc_no="WV 1222",
        remark="US$375匯美元,USD$375依週領當日匯率領台幣",
    )
    session.add(c)
    session.commit()
    got = session.get(Contract, c.id)
    assert got.bonus_day_of_month == 13
    assert got.fx_rate == "HKD7.83651"
    assert got.rate_coefficient == "20"
    assert got.doc_no == "WV 1222"


def test_overrides_default_to_empty(session):
    """覆寫欄位是人填的，匯入絕不碰它們。"""
    c = _contract(session)
    got = session.get(Contract, c.id)
    assert got.override_fx_rate is None
    assert got.override_rate_coefficient is None
    assert got.override_reason is None


def test_override_survives_on_the_row(session):
    """總表列 86：匯率原文留著，人工指定的 33.1 存在另一欄。"""
    c = _contract(session)
    c.override_fx_rate = "33.1"
    c.override_reason = "US$375匯美元,依週領當日匯率"
    session.commit()
    got = session.get(Contract, c.id)
    assert (got.fx_rate, got.override_fx_rate) == ("32.19", "33.1")


def test_lots_is_one_row_per_contract(session):
    """手數是一對一 —— contract_id 就是主鍵，塞第二列會撞。"""
    c = _contract(session)
    session.add(ContractLots(contract_id=c.id, lots="0.25", lot_days=30,
                             lots_subtotal="7.5"))
    session.commit()
    session.add(ContractLots(contract_id=c.id, lots="9"))
    with pytest.raises(IntegrityError):
        session.commit()


def test_lots_keeps_fractional_amounts_as_text(session):
    """手數是口數不是金額，走 Decimal 原文不走 micro-USD（-2.5、0.03 都要留得住）。"""
    c = _contract(session)
    session.add(ContractLots(contract_id=c.id, lots="-2.5", lot_days=16,
                             lots_subtotal="-40", compound_date=date(2025, 3, 4),
                             compound_monthly="0.03", compound_days=666,
                             compound_lots_subtotal="19.98"))
    session.commit()
    got = session.get(ContractLots, c.id)
    assert got.lots == "-2.5"
    assert got.compound_monthly == "0.03"
    assert got.compound_lots_subtotal == "19.98"


def test_deleting_contract_takes_its_lots(session):
    c = _contract(session)
    session.add(ContractLots(contract_id=c.id, lots="0.25"))
    session.commit()
    session.delete(c)
    session.commit()
    assert session.query(ContractLots).count() == 0
