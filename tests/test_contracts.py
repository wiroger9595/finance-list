from __future__ import annotations

from app.contracts import (
    CONTRACT_COMPARE_FIELDS,
    RowStatus,
    classify_rows,
    contract_key,
)


def _row(n, account="22168", trade_date="2026-12-21", **over):
    values = {"buy_account": account, "trade_date": trade_date, "sell_account": "22169",
              "client_name": "素", "amount_usd": 100, "bonus_day": "出金", "fx_rate": "32.19"}
    values.update(over)
    return n, values


def test_new_row_when_key_not_present():
    decisions = classify_rows([_row(4)], existing={}, compare_fields=CONTRACT_COMPARE_FIELDS)
    assert decisions[0].status is RowStatus.NEW


def test_identical_row_is_seen_not_error():
    _, values = _row(4)
    existing = {("22168", "2026-12-21"): values}
    decisions = classify_rows([_row(4)], existing=existing, compare_fields=CONTRACT_COMPARE_FIELDS)
    assert decisions[0].status is RowStatus.SEEN


def test_changed_value_is_conflict_and_names_the_field():
    _, old = _row(4, amount_usd=100)
    existing = {("22168", "2026-12-21"): old}
    decisions = classify_rows([_row(4, amount_usd=200)], existing=existing,
                              compare_fields=CONTRACT_COMPARE_FIELDS)
    assert decisions[0].status is RowStatus.CONFLICT
    assert decisions[0].differences == {"amount_usd": (100, 200)}


def test_duplicate_inside_the_same_batch_is_caught():
    # 總表是累積清單，同一個檔裡自己就可能重複列；只跟 DB 比會漏掉，
    # 兩列都寫進去就會撞唯一約束
    rows = [_row(4), _row(9)]
    decisions = classify_rows(rows, existing={}, compare_fields=CONTRACT_COMPARE_FIELDS)
    assert [d.status for d in decisions] == [RowStatus.NEW, RowStatus.SEEN]


def test_duplicate_inside_batch_with_different_values_is_conflict():
    rows = [_row(4, amount_usd=100), _row(9, amount_usd=200)]
    decisions = classify_rows(rows, existing={}, compare_fields=CONTRACT_COMPARE_FIELDS)
    assert [d.status for d in decisions] == [RowStatus.NEW, RowStatus.CONFLICT]


def test_missing_trade_date_cannot_be_identified():
    rows = [_row(4, trade_date=None)]
    decisions = classify_rows(rows, existing={}, compare_fields=CONTRACT_COMPARE_FIELDS)
    assert decisions[0].status is RowStatus.UNIDENTIFIABLE
    assert contract_key(rows[0][1]) is None


def test_leading_zero_accounts_are_different_contracts():
    # account_no transform 刻意保留前導零（帳號是識別字串不是數字），
    # 這裡不得自作主張正規化
    assert contract_key({"buy_account": "022168", "trade_date": "2026-12-21"}) != contract_key(
        {"buy_account": "22168", "trade_date": "2026-12-21"}
    )
