from __future__ import annotations

import pytest

from app.importing.mapper import MappingRule, apply_transform, map_row, missing_columns


def test_account_numbers_keep_leading_zeros():
    # 帳號是識別字串，掉了前導零就是另一個帳號
    assert apply_transform("0012345", "account_no", "帳號") == "0012345"


def test_money_becomes_micros():
    assert apply_transform("1,234.56", "money", "金額") == 1_234_560_000


def test_email_is_normalised_to_lowercase():
    assert apply_transform(" Alice@Example.COM ", "email", "信箱") == "alice@example.com"


@pytest.mark.parametrize("bad", ["alice", "alice@", "@example.com", "a b@c.com"])
def test_bad_email_is_an_error(bad):
    row = map_row(5, {"信箱": bad}, [MappingRule("信箱", "email", "email")])
    assert not row.ok
    assert "email" in row.errors[0].reason


def test_ambiguous_dates_are_not_guessed():
    # 03/04/2026 沒有明確格式時不該被猜成任何一邊
    row = map_row(2, {"日期": "03/04/2026"}, [MappingRule("日期", "d", "date")])
    assert not row.ok
    assert "日期格式不符" in row.errors[0].reason


def test_explicit_date_format_is_honoured():
    assert apply_transform("03/04/2026", "date:%d/%m/%Y", "日期") == "2026-04-03"


def test_iso_dates_work_without_configuration():
    assert apply_transform("2026-04-03", "date", "日期") == "2026-04-03"
    assert apply_transform("2026/04/03", "date", "日期") == "2026-04-03"


def test_required_empty_field_is_reported():
    row = map_row(9, {"金額": ""}, [MappingRule("金額", "amount", "money", required=True)])
    assert not row.ok
    assert row.errors[0].reason == "必填欄位是空的"


def test_optional_empty_field_becomes_none():
    row = map_row(9, {"備註": "  "}, [MappingRule("備註", "note", "text")])
    assert row.ok
    assert row.normalized == {"note": None}


def test_all_errors_in_a_row_are_collected_at_once():
    # 一格錯就中斷的話，使用者要匯入三次才看得到三個錯
    rules = [
        MappingRule("金額", "amount", "money"),
        MappingRule("日期", "date", "date"),
        MappingRule("信箱", "email", "email"),
    ]
    row = map_row(4, {"金額": "abc", "日期": "x", "信箱": "nope"}, rules)
    assert [e.column for e in row.errors] == ["金額", "日期", "信箱"]


def test_missing_columns_are_detected_before_row_processing():
    rules = [MappingRule("金額", "amount"), MappingRule("客戶信箱", "email")]
    assert missing_columns(rules, ["金額", "備註"]) == ["客戶信箱"]


def _mapping(target, source, transform="text", required=False, display=None):
    """模仿 FieldMapping 的最小物件 —— 這幾個函式只讀屬性，不需要碰 DB。"""
    from types import SimpleNamespace
    return SimpleNamespace(target_field=target, source_column=source,
                           transform=transform, required=required,
                           display_name=display)


MAPPINGS = [
    _mapping("trade_date", "日 期", "date"),
    _mapping("buy_account", "買 入 帳 號", "account_no", display="買入帳號"),
    _mapping("sell_account", "賣 出 帳 號", "account_no"),
]


def test_snapshot_takes_transform_from_the_internal_field_not_the_column():
    """重新配對來源欄位時型別不能跟著跑掉 —— transform 掛在內部欄位上。"""
    from app.importing.mapper import build_snapshot

    snapshot = build_snapshot(MAPPINGS, {"buy_account": "帳 號A"})

    row = next(r for r in snapshot if r["target_field"] == "buy_account")
    assert row["source_column"] == "帳 號A"
    assert row["transform"] == "account_no"
    assert row["display_name"] == "買入帳號"


def test_snapshot_keeps_unmapped_fields_with_a_null_source():
    """「當時決定不對」跟「當時沒有這個欄位」是兩件事，快照要分得出來。"""
    from app.importing.mapper import build_snapshot

    snapshot = build_snapshot(MAPPINGS, {"buy_account": "帳 號A", "sell_account": None})

    row = next(r for r in snapshot if r["target_field"] == "sell_account")
    assert row["source_column"] is None
    assert len(snapshot) == 3


def test_rules_from_snapshot_skips_unmapped_fields():
    """沒對到來源的欄位不產生 rule，map_row 就不會去檔案裡找一個不存在的欄。"""
    from app.importing.mapper import build_snapshot, rules_from_snapshot

    snapshot = build_snapshot(MAPPINGS, {"trade_date": "日 期", "buy_account": None,
                                         "sell_account": None})
    rules = rules_from_snapshot(snapshot)

    assert [r.target_field for r in rules] == ["trade_date"]
    assert rules[0].source_column == "日 期"


def test_identity_fields_must_be_mapped():
    from app.importing.mapper import validate_pairs

    problems = validate_pairs(MAPPINGS, {"buy_account": None, "trade_date": "日 期"},
                              ["日 期", "帳 號A"])

    assert len(problems) == 1
    assert "buy_account" in problems[0]


def test_two_fields_cannot_share_one_source_column():
    """放行的話兩欄會灌進一樣的值，而且不會有任何錯誤列。"""
    from app.importing.mapper import validate_pairs

    problems = validate_pairs(
        MAPPINGS,
        {"trade_date": "日 期", "buy_account": "帳 號A", "sell_account": "帳 號A"},
        ["日 期", "帳 號A"],
    )

    assert any("帳 號A" in p for p in problems)


def test_source_column_must_exist_in_the_file():
    from app.importing.mapper import validate_pairs

    problems = validate_pairs(MAPPINGS, {"trade_date": "日 期", "buy_account": "不存在的欄"},
                              ["日 期", "帳 號A"])

    assert any("不存在的欄" in p for p in problems)


def test_valid_pairs_have_no_problems():
    from app.importing.mapper import validate_pairs

    assert validate_pairs(
        MAPPINGS,
        {"trade_date": "日 期", "buy_account": "帳 號A", "sell_account": None},
        ["日 期", "帳 號A"],
    ) == []


def test_money_rounds_float_noise_from_excel():
    # openpyxl 把 86913 吐成 86912.99999999999，表尾的浮點尾數不該讓整列掉掉
    assert apply_transform("86912.99999999999", "money", "紅利") == 86_913_000_000


# ─── 紅利日拆欄與非數字匯率（spec 2026-12-28 §2）──────────────────────────

@pytest.mark.parametrize("text,day", [
    ("每月 02 號", 2),      # 來源檔就是補零又帶空格
    ("每月 29 號", 29),
    ("每月 2 號", 2),       # 不補零也要讀得到
    ("每月31號", 31),       # 沒有空格也要讀得到
])
def test_bonus_day_splits_out_the_day_of_month(text, day):
    assert apply_transform(text, "bonus_day", "紅利日") == {
        "bonus_day_of_month": day, "bonus_status": None,
    }


@pytest.mark.parametrize("status", ["出金", "平倉", "周年(已平倉)"])
def test_bonus_day_keeps_status_verbatim(status):
    """狀態不做 enum —— 出現沒見過的狀態不該整批擋掉。"""
    assert apply_transform(status, "bonus_day", "紅利日") == {
        "bonus_day_of_month": None, "bonus_status": status,
    }


def test_unknown_bonus_day_status_is_not_an_error():
    assert apply_transform("轉倉", "bonus_day", "紅利日") == {
        "bonus_day_of_month": None, "bonus_status": "轉倉",
    }


def test_split_transform_lands_both_fields_in_normalized():
    """field_mapping 只有一列，normalized 卻要出現兩個 key。"""
    row = map_row(4, {"紅利日": "每月 29 號"},
                  [MappingRule("紅利日", "bonus_day", "bonus_day")])
    assert row.ok
    assert row.normalized == {"bonus_day_of_month": 29, "bonus_status": None}


def test_non_numeric_rate_is_kept_verbatim_instead_of_failing():
    """總表列 86 的 HKD7.83651。

    濾掉這一列會讓 20261212-20261218 的紅利合計少 24,825；把 HKD 砍掉只留
    7.83651 會算出 5,877（差 18,948 而且不報錯）。所以原文照存，由第②段擋。
    """
    assert apply_transform("HKD7.83651", "decimal_text", "匯率") == "HKD7.83651"


def test_numeric_rate_is_still_normalised():
    # 與既有的 decimal 一致：逗號拿掉，尾零保留（Decimal 不會替你四捨五入）
    assert apply_transform("1,234.5", "decimal_text", "匯率") == "1234.5"
    assert apply_transform("33.100", "decimal_text", "匯率") == "33.100"


def test_non_numeric_rate_does_not_make_the_row_fail():
    row = map_row(86, {"匯率": "HKD7.83651"},
                  [MappingRule("匯率", "fx_rate", "decimal_text")])
    assert row.ok
    assert row.normalized == {"fx_rate": "HKD7.83651"}


# ─── 非美元金額（HK30）────────────────────────────────────────────────────

def test_money_text_normalises_a_plain_amount():
    assert apply_transform("1,234.56", "money_text", "金額") == {
        "amount_usd": 1_234_560_000, "amount_raw": None,
    }


def test_money_text_keeps_a_foreign_currency_amount_verbatim():
    """總表的 'HK30' 是港幣，倍數只有 Eda 知道，系統不猜也不丟。"""
    assert apply_transform("HK30", "money_text", "金額") == {
        "amount_usd": None, "amount_raw": "HK30",
    }


def test_money_text_does_not_reject_the_row():
    """money 會把整列擋成錯誤列，money_text 不會 —— 其餘欄位照樣進得來。"""
    row = map_row(86, {"金額": "HK30", "姓名": "陳○明"}, [
        MappingRule("金額", "amount_usd", "money_text"),
        MappingRule("姓名", "client_name", "text"),
    ])
    assert row.ok
    assert row.normalized == {
        "amount_usd": None, "amount_raw": "HK30", "client_name": "陳○明",
    }
