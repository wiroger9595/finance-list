from __future__ import annotations

from app.contracts import (
    CONTRACT_COMPARE_FIELDS,
    RowStatus,
    classify_rows,
    contract_key,
    LOTS_FIELDS,
)


def _row(n, account="22168", trade_date="2026-12-21", **over):
    values = {"buy_account": account, "trade_date": trade_date, "sell_account": "22169",
              "client_name": "素", "amount_usd": 100, "fx_rate": "32.19",
              "bonus_day_of_month": None, "bonus_status": "出金"}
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


# ─── 總表欄位擴充（spec 2026-12-28 §1／§2）────────────────────────────────

def test_override_fields_are_never_compared():
    """人工指定的匯率與係數不能進比對清單。

    進去的話下一次重匯會把它們一起「寫回」成 None —— 總表列 86 的 33.1 靜悄悄
    消失，報表數字變了也沒有人會知道。這是 spec §2 點名的坑。
    """
    assert [f for f in CONTRACT_COMPARE_FIELDS if f.startswith("override_")] == []


def test_imported_columns_are_all_compared():
    """Eda 改哪一欄都要看得出來，所以從檔案讀進來的欄位全部都要比對。"""
    assert set(CONTRACT_COMPARE_FIELDS) == {
        "sell_account", "client_name", "amount_usd", "amount_raw", "fx_rate",
        "bonus_day_of_month", "bonus_status", "rate_coefficient", "bonus_days",
        "receipt_note",
        "bonus", "bonus_3pct", "bonus_3pct_third", "entry_cost", "subtotal", "amount_twd",
        "doc_no", "remark",
    }


def test_lots_fields_are_separate_from_contract_fields():
    """手數／複利是另一張表，兩份清單不能有交集。"""
    assert set(LOTS_FIELDS).isdisjoint(CONTRACT_COMPARE_FIELDS)
    assert set(LOTS_FIELDS) == {
        "system_date", "lots", "lot_days", "lots_subtotal",
        "compound_date", "compound_monthly", "compound_days", "compound_lots_subtotal",
    }


def test_every_manual_entry_field_has_a_form_definition():
    """MANUAL_ENTRY_FIELDS 是推導出來的，FIELDS 是手寫的 —— 兩份要對得起來。

    Eda 的檔案多一欄時 MANUAL_ENTRY_FIELDS 會自己長出來，但 contract_entry
    的 FIELDS 不會，於是 _parse 在 FIELDS[field] 噴 KeyError，整個
    /contracts/new 變 500 —— 而錯誤訊息完全不會提到這兩份清單。
    """
    from app.contract_entry import FIELDS
    from app.contracts import MANUAL_ENTRY_FIELDS

    missing = set(MANUAL_ENTRY_FIELDS) - set(FIELDS)
    assert not missing, f"這幾欄要在 contract_entry.FIELDS 補上標籤與型別：{missing}"


def test_amount_raw_is_compared_so_a_fixed_cell_shows_up():
    """Eda 把 'HK30' 改成真的美元數字時，那一列要是 CONFLICT 不是 SEEN。

    不比對的話，原文會一直留在畫面上說這列沒定價，而檔案其實已經修好了。
    """
    _, old = _row(4, amount_usd=None, amount_raw="HK30")
    existing = {("22168", "2026-12-21"): old}
    decisions = classify_rows([_row(4, amount_usd=300, amount_raw=None)],
                              existing=existing, compare_fields=CONTRACT_COMPARE_FIELDS)
    assert decisions[0].status is RowStatus.CONFLICT
    assert decisions[0].differences["amount_raw"] == ("HK30", None)


def test_amount_raw_is_not_offered_on_the_manual_form():
    """原文是檔案裡長怎樣的紀錄。人在表單上填的只有美元金額，沒有原文可言。"""
    from app.contracts import MANUAL_ENTRY_FIELDS

    assert "amount_raw" not in MANUAL_ENTRY_FIELDS
