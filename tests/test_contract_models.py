from __future__ import annotations

from datetime import date

import pytest
from sqlalchemy.exc import IntegrityError

from app.models import BonusPeriod, Contract, ImportBatch, SourceProfile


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
        client_name="素", amount_usd=-100_000_000_000, bonus_day="出金", fx_rate="32.19",
    )
    session.add(c)
    session.commit()
    return c


def test_same_account_different_date_are_different_contracts(session):
    _contract(session, trade_date=date(2026, 11, 26))
    _contract(session, trade_date=date(2026, 11, 19))
    assert session.query(Contract).count() == 2


def test_same_account_same_date_violates_unique(session):
    _contract(session)
    with pytest.raises(IntegrityError):
        _contract(session)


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
