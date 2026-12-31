"""拿 Eda 的 6 張真實週表反推驗證產生器。

這一組釘的是**規則**：從總表的 371 列出發，系統自己算出來的那一期，列集合
與每一欄金額要跟 Eda 手上那張表對得起來。規則寫在 app/weekly.py 的 docstring，
是 2026-12-29 反推出來的，不是從規格 PDF 抄的 —— 所以它必須被實際數字釘住，
不然改壞了沒有人會發現。

檔案是 tests/fixtures/w-project-sample.xlsx，與 test_w_master_import.py 同一份。

**不經過資料庫**：總表有 13 組「帳號＋進場日」重複（A0，Eda 尚未給列編號），
進了 DB 會被合併成 13 列、少掉 21 列。產生器是純函式，這裡直接餵 371 列，
驗收數字才是完整的。DB 那條線少發多少，由路由層的碰撞警示負責講出來。
"""

from __future__ import annotations

import pathlib
from datetime import date, datetime
from decimal import Decimal

import pytest
from openpyxl import load_workbook

from app import weekly
from app.importing.mapper import apply_transform
from app.importing.parser import parse_xlsx
from app.money import from_micros

SAMPLE = pathlib.Path(__file__).parent / "fixtures" / "w-project-sample.xlsx"

# 產生器用得到的欄位。完整對照見 test_w_master_import.W_MASTER_MAPPING ——
# 這裡只取算錢要用的那幾欄，多對幾欄不會讓驗收更準，只會讓失敗訊息更難讀。
MASTER_FIELDS = (
    ("日 期", "trade_date", "date"),
    ("帳 號A", "buy_account", "account_no"),
    ("金額(US$)", "amount_usd", "money"),
    ("紅利日", "bonus_day", "bonus_day"),
    ("匯率", "fx_rate", "decimal_text"),
    ("日", "rate_coefficient", "decimal"),
    ("天數A", "bonus_days", "int"),
)

# 人工指定的匯率與係數。網頁介面排在第③段，驗收先在這裡塞 ——
# 列 86 的匯率在檔案裡是 'HKD7.83651'（Eda 標記「這列要人工指定」的寫法），
# 列 224 的係數 Eda 另外交代用 18。兩者都是設計文件 §1 點名的案例。
OVERRIDES = {
    86: {"override_fx_rate": "33.1"},
    224: {"override_rate_coefficient": "18"},
}

WEEKS = (
    "20261128-20261204", "20261205-20261211", "20261212-20261218",
    "20261219-20261225", "20261226-20270101", "20270102-20270108",
)

# 週表的欄位位置。表頭只有「帳 號」兩次、「0.03」是數字，用位置取比用名稱穩
_COL = {"date": 1, "buy": 2, "amount": 5, "bonus_day": 6, "fx": 7,
        "bonus": 8, "bonus_3pct": 9, "bonus_3pct_third": 10,
        "entry_cost": 11, "subtotal": 12, "mt_debit": 13}

# 檔案自己對不起來的地方。產生器照總表的公式算（見 app/weekly.py 的 _twd／
# _exact 與 _MT_COEFFICIENT），所以這幾格一定對不上 —— 列在這裡是為了讓
# 「對不上的就是這幾格、不多也不少」本身成為斷言。Eda 回覆後這份會縮短。
#
# 方向要講清楚：**差異幾乎都是檔案多進了位**。總表 K 業績3% 與 M 進場耗損
# 的公式沒有 ROUND，Eda 謄到週表時手打成整數；我們照公式留小數。
#
# (期間, 買入帳號, 進場日, 欄位): 為什麼
KNOWN_DIFFERENCES = {
    # ── MT 扣帳係數 ──
    # 同一批 6 張合約，下一期 20261226-20270101 用的 MT 係數是 20 ——
    # 兩週不一樣，是手打的不一致，不是規則
    ("20261128-20261204", "50234", date(2026, 7, 30), "mt_debit"): "MT 係數檔案用 17",
    ("20261128-20261204", "50062", date(2026, 6, 30), "mt_debit"): "MT 係數檔案用 17",
    ("20261128-20261204", "50349", date(2026, 6, 30), "mt_debit"): "MT 係數檔案用 17",
    ("20261128-20261204", "50234", date(2025, 12, 30), "mt_debit"): "MT 係數檔案用 17",
    ("20261128-20261204", "50302", date(2025, 10, 30), "mt_debit"): "MT 係數檔案用 17",
    ("20261128-20261204", "50230", date(2025, 10, 30), "mt_debit"): "MT 係數檔案用 17",

    # ── 紅利欄：這一格是檔案裡現打的公式，而總表的 J 欄公式包著 ROUND ──
    # 同一張表的其他列都是貼上去的整數值，只有這一格漏了
    ("20261212-20261218", "50025", date(2024, 10, 11), "bonus"): "檔案現打公式未包 ROUND，留著 .5",
    ("20261212-20261218", "50025", date(2024, 10, 11), "subtotal"): "跟著 bonus",

    # ── 業績3%：總表 K 欄公式沒有 ROUND，這 3 格是檔案手打進位 ──
    # 另外 5 列的 3% 欄跟公式分毫不差（連 49432.5、4963.5 的 .5 都留著），
    # 所以不進位才是規則，這 3 格是手誤
    ("20261128-20261204", "50029", date(2026, 11, 26), "bonus_3pct"): "檔案進位 4954.5→4955",
    ("20261128-20261204", "50234", date(2026, 11, 26), "bonus_3pct"): "檔案進位 4954.5→4955",
    ("20261226-20270101", "50281", date(2026, 12, 22), "bonus_3pct"): "檔案進位 9925.5→9926",

    # ── 進場耗損：總表 M 欄公式沒有 ROUND，但週表這一欄 8 列全被進成整數 ──
    ("20261128-20261204", "50029", date(2026, 11, 26), "entry_cost"): "檔案進位 247.725→248",
    ("20261128-20261204", "50234", date(2026, 11, 26), "entry_cost"): "檔案進位 247.725→248",
    ("20261205-20261211", "50034", date(2026, 12, 4), "entry_cost"): "檔案進位 2471.625→2472",
    ("20261212-20261218", "50195", date(2026, 12, 10), "entry_cost"): "檔案進位 991.5→992",
    ("20261219-20261225", "50234", date(2026, 12, 18), "entry_cost"): "檔案捨去 248.4→248",
    ("20261226-20270101", "50195", date(2026, 12, 24), "entry_cost"): "檔案進位 248.175→248",
    ("20261226-20270101", "50281", date(2026, 12, 22), "entry_cost"): "檔案進位 496.275→496",
    ("20270102-20270108", "50062", date(2026, 12, 28), "entry_cost"): "檔案捨去 124.05→124",

    # ── 業績列的小計跟著上面兩欄差 ──
    ("20261128-20261204", "50029", date(2026, 11, 26), "subtotal"): "跟著 bonus_3pct 與 entry_cost",
    ("20261128-20261204", "50234", date(2026, 11, 26), "subtotal"): "跟著 bonus_3pct 與 entry_cost",
    ("20261205-20261211", "50034", date(2026, 12, 4), "subtotal"): "跟著 entry_cost",
    ("20261212-20261218", "50195", date(2026, 12, 10), "subtotal"): "跟著 entry_cost",
    ("20261219-20261225", "50234", date(2026, 12, 18), "subtotal"): "跟著 entry_cost",
    ("20261226-20270101", "50195", date(2026, 12, 24), "subtotal"): "跟著 entry_cost",
    ("20261226-20270101", "50281", date(2026, 12, 22), "subtotal"): "跟著 bonus_3pct 與 entry_cost",
    ("20270102-20270108", "50062", date(2026, 12, 28), "subtotal"): "跟著 entry_cost",
}

# 這一期的 MT 扣帳欄整欄空白 —— Eda 還沒填，不是算錯。整欄跳過比逐格列進
# KNOWN_DIFFERENCES 誠實：那不是 72 個不同的問題，是一個
MT_NOT_FILLED = frozenset({"20270102-20270108"})


@pytest.fixture(scope="module")
def master() -> list[dict]:
    """總表 371 列，走正式的 parser 與 transform，與匯入同一條路。"""
    parsed = parse_xlsx(SAMPLE.read_bytes(), sheet_name="總表", header_row=3)
    rows = []
    for row in parsed.rows:
        record: dict = {"id": row.row_number}
        for column, field, transform in MASTER_FIELDS:
            value = apply_transform(row.values.get(column), transform, column)
            # bonus_day 是 split transform：一格轉出兩個欄位
            record.update(value) if isinstance(value, dict) else record.update({field: value})
        # transform 的 date 回傳 ISO 字串（寫入層交給 SQLAlchemy 轉）；產生器
        # 拿到的是 DB 出來的 date 物件，所以這裡補上那一步
        if record["trade_date"] is not None:
            record["trade_date"] = date.fromisoformat(record["trade_date"])
        record.update(OVERRIDES.get(row.row_number, {}))
        rows.append(record)
    return rows


def _period(name: str) -> tuple[date, date]:
    return (datetime.strptime(name[:8], "%Y%m%d").date(),
            datetime.strptime(name[9:], "%Y%m%d").date())


def _decimal(value) -> Decimal | None:
    """週表格子裡的數字。走 repr 還原使用者看到的那個數，與 parser 同一招。

    空字串當成沒有值：Eda 的表裡有些格子是算不出來時回 "" 的公式，那跟真的
    空白是同一件事。
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return Decimal(repr(value)) if isinstance(value, float) else Decimal(str(value))


@pytest.fixture(scope="module")
def expected() -> dict[str, dict]:
    """Eda 那 6 張表：key 是 (買入帳號, 進場日)，value 是每一欄的金額。"""
    workbook = load_workbook(SAMPLE, read_only=False, data_only=True)
    try:
        out = {}
        for name in WEEKS:
            sheet = workbook[name]
            rows = {}
            for index in range(1, sheet.max_row + 1):
                first = sheet.cell(index, _COL["date"]).value
                if not isinstance(first, (datetime, date)):
                    continue
                trade_date = first.date() if isinstance(first, datetime) else first
                account = str(sheet.cell(index, _COL["buy"]).value)
                amount = _decimal(sheet.cell(index, _COL["amount"]).value)
                rows.setdefault((account, trade_date, amount), []).append({
                    field: _decimal(sheet.cell(index, column).value)
                    for field, column in _COL.items()
                    if field not in ("date", "buy", "bonus_day")
                })
            out[name] = rows
        return out
    finally:
        workbook.close()


def _generated(master: list[dict], name: str) -> tuple[dict, list]:
    """(依 key 分組的列, 全部的列)。

    key 帶上金額是因為 A0 還沒解決：13 組「帳號＋進場日」重複，而那是不同的錢
    （同一個帳號同一天簽了四張不同金額的合約）。只拿帳號＋日期當 key 會把它們
    壓成一列，列集合看起來還是對的，合計卻少掉十幾萬。
    """
    start, end = _period(name)
    report = weekly.generate(master, period_start=start, period_end=end)
    by_row = {row["id"]: row for row in master}
    grouped: dict = {}
    for line in report.lines:
        source = by_row[line.key]
        key = (source["buy_account"], source["trade_date"],
               from_micros(source["amount_usd"]))
        grouped.setdefault(key, []).append(line)
    return grouped, report.lines


@pytest.mark.parametrize("name", WEEKS)
def test_列集合與_eda_的週表完全一致(master, expected, name):
    """漏一列就是少發一個客戶的錢，多一列就是多發 —— 這一條不接受任何差異。"""
    produced, _ = _generated(master, name)
    assert set(produced) - set(expected[name]) == set(), "系統多產了這些列"
    assert set(expected[name]) - set(produced) == set(), "系統漏掉了這些列"
    counts = {key: (len(lines), len(expected[name][key])) for key, lines in produced.items()}
    assert {k: v for k, v in counts.items() if v[0] != v[1]} == {}, "同一組的列數對不上"


def test_六期的金額差異剛好是已知的那幾格(master, expected):
    """對不上的格子必須剛好是 KNOWN_DIFFERENCES，不多也不少。

    少了代表 Eda 修好了檔案（那份清單該縮短）；多了代表規則被改壞了。
    """
    found = {}
    for name in WEEKS:
        produced, _ = _generated(master, name)
        for key, lines in produced.items():
            # 同一組裡有多列時（A0 的重複合約）照小計排序後逐一對 —— 它們的
            # 金額各不相同，排序之後配對是穩定的
            ours = sorted(lines, key=lambda line: line.subtotal)
            theirs = sorted(expected[name][key], key=lambda row: row["subtotal"] or 0)
            for line, row in zip(ours, theirs):
                for field in ("bonus", "bonus_3pct", "bonus_3pct_third", "entry_cost",
                              "subtotal", "mt_debit"):
                    if field == "mt_debit" and name in MT_NOT_FILLED:
                        continue
                    want = row[field]
                    got = getattr(line, field)
                    got = None if got is None else from_micros(got)
                    # 來源檔的空白與算出來的 0 是同一件事（條件不成立就沒這筆錢）
                    if (want or 0) != (got or 0):
                        found[(name, key[0], key[1], field)] = (want, got)

    assert set(found) == set(KNOWN_DIFFERENCES), (
        f"新出現：{set(found) - set(KNOWN_DIFFERENCES)}；"
        f"消失了：{set(KNOWN_DIFFERENCES) - set(found)}"
    )


@pytest.mark.parametrize(
    "name,total",
    [
        ("20261128-20261204", Decimal("525920")),
        ("20261205-20261211", Decimal("338608")),
        ("20261212-20261218", Decimal("634698")),   # 檔案是 634697.5，見 KNOWN_DIFFERENCES
        ("20261219-20261225", Decimal("714532")),
        ("20261226-20270101", Decimal("550384")),
        ("20270102-20270108", Decimal("492353")),
    ],
)
def test_每期紅利合計(master, expected, name, total):
    """Eda 表上那一格「紅利合計」。單筆對得上但合計對不上代表列集合錯了。"""
    _, lines = _generated(master, name)
    got = sum(from_micros(line.subtotal) for line in lines if line.section == weekly.BONUS)
    assert got == total


# ─── 發放日一定落在期間內（2026-12-29）────────────────────────────────────

def _one_contract(**over):
    row = {"id": 1, "trade_date": date(2026, 12, 4), "bonus_day_of_month": 5,
           "amount_usd": 50_000_000_000, "fx_rate": "32.955",
           "rate_coefficient": "20", "bonus_days": 30}
    row.update(over)
    return [row]


def test_every_line_has_a_payout_date_inside_the_period():
    """**這一欄只放期間內的日期。** 紅利列與業績列都一樣。

    一度把業績列那一欄改成入金日（想對照總表 A 欄），結果每一筆業績列的日期
    都落在期間外 —— 「12/05～12/11 這一期怎麼會有 12/04」。入金日本來就在
    「進場日期」那一欄看得到，不需要第二個地方放它。
    """
    start, end = date(2026, 12, 5), date(2026, 12, 11)
    report = weekly.generate(_one_contract(), period_start=start, period_end=end)
    assert report.lines, "這組資料應該算得出東西"
    for line in report.lines:
        assert start <= line.payout_date <= end, (
            f"{line.section} 的日期 {line.payout_date} 落在 {start}～{end} 之外"
        )


def test_a_perf3_line_is_dated_by_its_maturity():
    """進場滿 7 天那一天：12-04 + 7 = 12-11。"""
    report = weekly.generate(_one_contract(),
                             period_start=date(2026, 12, 5), period_end=date(2026, 12, 11))
    perf = [line for line in report.lines if line.section == weekly.PERF3]
    assert len(perf) == 1
    assert perf[0].payout_date == date(2026, 12, 11)


def test_the_entry_plus_seven_rule_decides_membership():
    """判準不變：進場滿 7 天那一天要落在本期。"""
    inside = weekly.generate(_one_contract(),
                             period_start=date(2026, 12, 5), period_end=date(2026, 12, 11))
    outside = weekly.generate(_one_contract(),
                              period_start=date(2026, 12, 12), period_end=date(2026, 12, 18))
    assert [l.section for l in inside.lines].count(weekly.PERF3) == 1
    assert [l.section for l in outside.lines].count(weekly.PERF3) == 0


# ─── 非美元金額的人工指定（總表的 'HK30'）─────────────────────────────

def test_an_overridden_amount_is_used_for_the_payout():
    """金額的人工指定與匯率的人工指定同一條規則：有就用它。"""
    rows = _one_contract(amount_usd=None, amount_raw="HK30",
                         override_amount_usd=50_000_000_000)
    report = weekly.generate(rows, period_start=date(2026, 12, 5),
                             period_end=date(2026, 12, 11))
    baseline = weekly.generate(_one_contract(), period_start=date(2026, 12, 5),
                               period_end=date(2026, 12, 11))
    assert [l.subtotal for l in report.lines] == [l.subtotal for l in baseline.lines]


def test_an_unpriced_amount_is_blocked_and_says_why():
    """擋下來要講得出是哪一欄 —— 「金額是空的」會讓人去看一格其實有字的格子。"""
    rows = _one_contract(amount_usd=None, amount_raw="HK30")
    report = weekly.generate(rows, period_start=date(2026, 12, 5),
                             period_end=date(2026, 12, 11))
    assert report.lines == []
    assert report.blocked
    assert "HK30" in report.blocked[0].reason
