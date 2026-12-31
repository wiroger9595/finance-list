"""統計頁的數字。

釘死四件最容易悄悄錯掉的事：總表的負數列有沒有被認成出金（而不是負的入金）、
快照上的台幣有沒有換回美元、週表還沒產到的那一段有沒有被當成 0、以及四張圖的
合計彼此對不對得起來。
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from app import stats
from app.models import Client, Contract, WeeklyPayout, WeeklyReport

USD = 1_000_000  # micros


def payout(contract_id, day, *, subtotal, fx="31.0", mt=None, report_id=1,
           bonus=None, perf3=None, third=None, cost=None):
    """一列發放。金額給的是台幣元，比照快照存成 micros。"""
    return WeeklyPayout(
        contract_id=contract_id, period_start=day, period_end=day,
        section="bonus", payout_date=day,
        bonus=bonus and bonus * USD, bonus_3pct=perf3 and perf3 * USD,
        bonus_3pct_third=third and third * USD, entry_cost=cost and cost * USD,
        subtotal=subtotal * USD, mt_debit=mt and mt * USD,
        used_fx_rate=fx, report_id=report_id,
    )


@pytest.fixture
def filled(session):
    """兩位客戶、三張合約、一期快照（產到 12/18 為止）。"""
    session.add_all([
        Client(code="BKS-AAA111", name="陳○明"),
        Client(code="BKS-BBB222", name="林○華"),
    ])
    session.add_all([
        Contract(id=1, buy_account="50001", trade_date=date(2026, 12, 2),
                 amount_usd=100_000 * USD, client_code="BKS-AAA111"),
        Contract(id=2, buy_account="50002", trade_date=date(2026, 12, 9),
                 amount_usd=60_000 * USD, client_code="BKS-BBB222"),
        # 沒有客戶編號 —— 排行要把它單獨列出來，不併進「其他」
        Contract(id=3, buy_account="50003", trade_date=date(2026, 12, 16),
                 amount_usd=40_000 * USD, client_code=None),
    ])
    session.add(WeeklyReport(id=1, period_start=date(2026, 12, 12),
                             period_end=date(2026, 12, 18),
                             rule_version="v1", generated_by="robert"))
    session.add_all([
        # 台幣 31,000 ÷ 31.0 = 1,000 美元
        payout(1, date(2026, 12, 14), subtotal=31_000, fx="31.0", mt=120,
               bonus=40_000, perf3=10_000, third=12_000, cost=7_000),
        payout(2, date(2026, 12, 16), subtotal=62_000, fx="31.0", mt=80),
    ])
    session.commit()
    return session


@pytest.fixture
def with_outflow(filled):
    """在 filled 之上加三列，把出金規則的三種情況一次擺齊。

    規則：總表上 bonus_status 標「出金」而且金額為負的那一列才是客戶出金
    （Robert 定案，2026-12-31）。正數那幾列是被標記「已出金」的原始進場列，
    它們仍然是入金 —— 狀態欄講的是這張合約後來怎麼了。
    """
    filled.add_all([
        # 客戶出金：金額為負、狀態「出金」
        Contract(id=4, buy_account="50004", trade_date=date(2026, 12, 20),
                 amount_usd=-25_000 * USD, bonus_status="出金",
                 client_code="BKS-AAA111"),
        # 狀態是「出金」但金額為正 —— 那是當初的進場列，算入金
        Contract(id=5, buy_account="50005", trade_date=date(2026, 12, 21),
                 amount_usd=15_000 * USD, bonus_status="出金",
                 client_code="BKS-BBB222"),
        # 金額為負、狀態卻是「平倉」—— 兩邊都不算，只記次數
        Contract(id=6, buy_account="50006", trade_date=date(2026, 12, 22),
                 amount_usd=-8_000 * USD, bonus_status="平倉",
                 client_code="BKS-BBB222"),
    ])
    filled.commit()
    return filled


def test_出金是總表上標出金的負數列(with_outflow):
    total = stats.summary(with_outflow, date(2026, 12, 1), date(2026, 12, 31))
    assert total.outflow == 25_000 * USD      # 取絕對值，不是 -25,000


def test_狀態標出金但金額為正的列仍然是入金(with_outflow):
    """狀態欄講的是這張合約後來怎麼了，不是這一列記的是哪一種錢。"""
    total = stats.summary(with_outflow, date(2026, 12, 1), date(2026, 12, 31))
    assert total.inflow == (200_000 + 15_000) * USD
    assert total.contracts == 4


def test_負數列不會被當成負的入金扣掉(with_outflow):
    """最容易悄悄錯掉的一種：出金列留在入金那一側，入金就變成淨額，
    而且畫面上看不出少了什麼。"""
    total = stats.summary(with_outflow, date(2026, 12, 1), date(2026, 12, 31))
    # 215,000 而不是 215,000 - 25,000 - 8,000
    assert total.inflow == 215_000 * USD


def test_負數但狀態不是出金的列兩邊都不算只記次數(with_outflow):
    """實測總表有 6 列是這樣（都是「平倉」）。猜哪一邊都是一筆錯帳，
    所以兩邊都不算，由畫面問得出來。"""
    total = stats.summary(with_outflow, date(2026, 12, 1), date(2026, 12, 31))
    assert total.unclassified == 1
    assert total.outflow == 25_000 * USD      # 那 8,000 沒有混進出金
    assert total.inflow == 215_000 * USD      # 也沒有混進入金


def test_未分類的列在畫面上講出來(client, user, with_outflow):
    login(client)
    res = client.get("/stats/panel/kpi?from=2026-12-01&to=2026-12-31")
    assert "1 列的金額是負數、狀態卻不是「出金」" in res.text


def test_累積出金不是零(with_outflow):
    """Robert 回報的那張圖：累積成長的出金畫成 0，但總表裡每一筆出金都有記錄。

    出金曾經只讀 weekly_payout，而那張快照被 migration f2a61c84de95 連帶清空
    （DROP TABLE contract 觸發 ON DELETE CASCADE），整條曲線就貼著零線。
    """
    growth = stats.cumulative(with_outflow, date(2026, 12, 1), date(2026, 12, 31),
                              stats.DAY)
    assert growth[-1][2] == 25_000 * USD
    assert growth[-1][1] == 215_000 * USD
    assert growth[-1][1] - growth[-1][2] == 190_000 * USD


def test_排行的出金跟著算到那位客戶身上(with_outflow):
    rows = stats.ranking(with_outflow, date(2026, 12, 1), date(2026, 12, 31))
    by_name = {r.name: r for r in rows}
    assert by_name["陳○明"].outflow == 25_000 * USD
    assert by_name["林○華"].outflow == 0      # 那 8,000 是平倉，不算出金


def test_台幣小計換回美元(filled):
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    # 31,000 + 62,000 台幣 ÷ 31 = 3,000 美元，不是 93,000
    assert total.payouts == 3_000 * USD
    assert total.inflow == 200_000 * USD
    assert total.contracts == 3
    # 快照的小計不進 outflow：那一格是客戶出金，兩種是不同的錢
    assert total.outflow == 0


def test_MT扣帳不換匯(filled):
    """mt_debit 本來就是美元，再除一次匯率會少 31 倍。"""
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert total.mt_debit == 200 * USD


def test_出金組成四個分量都換成美元(filled):
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    # 40,000 / 10,000 / 12,000 / 7,000 台幣 ÷ 31
    assert total.parts == [
        pytest.approx(40_000 / 31 * USD, rel=1e-6),
        pytest.approx(10_000 / 31 * USD, rel=1e-6),
        pytest.approx(12_000 / 31 * USD, rel=1e-6),
        pytest.approx(7_000 / 31 * USD, rel=1e-6),
    ]


def test_匯率解不出來的列不算成零(filled):
    """人工標記的匯率（HKD7.83651）換不回來，要算成「沒算進來」而不是 0 元出金。"""
    filled.add(payout(1, date(2026, 12, 17), subtotal=50_000, fx="HKD7.83651"))
    filled.commit()
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert total.unconvertible == 1
    assert total.payouts == 3_000 * USD      # 那一列沒有被當成 0 加進來


def test_餘額畫到期間最後一天不被週表截斷(filled):
    """出金改讀總表之後，週表產到哪一天跟餘額算不算得出來沒有關係了。

    這條規矩 2026-12-31 反過來：原本停在 covered_through 是因為出金來自快照，
    停住才不會把未知畫成 0；現在停住反而會砍掉算得出來的那一段。
    """
    rows = stats.series(filled, date(2026, 12, 1), date(2026, 12, 31), stats.DAY)
    balance, opening = stats.balance_series(filled, date(2026, 12, 1), date(2026, 12, 31), rows)
    assert stats.covered_through(filled) == date(2026, 12, 18)
    assert balance[-1][0].end == date(2026, 12, 31)
    assert opening == 0                      # 12/01 之前沒有任何資料
    # 三張合約進場、沒有任何出金列
    assert balance[-1][1] == 200_000 * USD


def test_期初是區間之前累積下來的(filled):
    """區間從 12/10 開始時，12/02 與 12/09 那兩張合約的錢要算在期初，不是憑空消失。"""
    assert stats.opening_balance(filled, date(2026, 12, 10)) == 160_000 * USD


def test_各桶加總等於總計(filled):
    """同一頁上的圖與上方四格不能各說各話。"""
    start, end = date(2026, 12, 1), date(2026, 12, 31)
    total = stats.summary(filled, start, end)
    rows = stats.series(filled, start, end, stats.DAY)
    assert sum(f.inflow for _, f in rows) == total.inflow
    assert sum(f.outflow for _, f in rows) == total.outflow
    assert sum(f.payouts for _, f in rows) == total.payouts
    assert sum(f.mt_debit for _, f in rows) == total.mt_debit


def test_排行把未關聯單獨列出來(filled):
    rows = stats.ranking(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert [r.name for r in rows] == ["陳○明", "林○華", "未關聯"]
    assert rows[0].inflow == 100_000 * USD
    assert rows[0].outflow == 0               # 這份 fixture 沒有出金列
    assert rows[-1].inflow == 40_000 * USD


def test_排行前十之外併成其他(session):
    session.add_all([Client(code=f"BKS-{i:06d}", name=f"客戶{i}") for i in range(12)])
    session.add_all([
        Contract(id=i + 1, buy_account=f"6{i:04d}", trade_date=date(2026, 12, 3),
                 amount_usd=(12 - i) * USD, client_code=f"BKS-{i:06d}")
        for i in range(12)
    ])
    session.commit()
    rows = stats.ranking(session, date(2026, 12, 1), date(2026, 12, 31))
    assert len(rows) == 11
    assert rows[-1].name == "其他 2 位"
    assert rows[-1].inflow == (2 + 1) * USD   # 最小的兩位


@pytest.mark.parametrize("days, grain", [(31, stats.DAY), (120, stats.WEEK), (500, stats.MONTH)])
def test_期間拉長自動換粒度(days, grain):
    start = date(2026, 1, 1)
    assert stats.grain_for(start, start + timedelta(days=days - 1)) == grain


def test_分桶接得起來沒有縫():
    slots = stats.buckets(date(2026, 1, 1), date(2026, 3, 15), stats.MONTH)
    assert [(b.start, b.end) for b in slots] == [
        (date(2026, 1, 1), date(2026, 1, 31)),
        (date(2026, 2, 1), date(2026, 2, 28)),
        (date(2026, 3, 1), date(2026, 3, 15)),
    ]


def test_累積曲線的落差就是剩餘金額(filled):
    """圖⑤那塊填色面積＝圖①那條餘額線。兩張圖畫的是同一筆錢，不能各算各的。"""
    start, end = date(2026, 12, 1), date(2026, 12, 31)
    rows = stats.series(filled, start, end, stats.DAY)
    balance, _ = stats.balance_series(filled, start, end, rows)
    growth = stats.cumulative(filled, start, end, stats.DAY)
    assert [(b.start, cin - cout) for b, cin, cout in growth] == \
           [(b.start, v) for b, v in balance]


def test_累積從區間之前接著算(filled):
    """12/10 起算時，12/02 與 12/09 那兩張合約要墊在起點 —— 不然曲線從 0 重新長，
    畫的就不是累積而是當期淨額。"""
    growth = stats.cumulative(filled, date(2026, 12, 10), date(2026, 12, 31), stats.DAY)
    assert growth[0][1] >= 160_000 * USD


def test_累積畫到期間最後一天不被週表截斷(filled):
    """與 balance_series 同一條規矩（2026-12-31 反轉）。"""
    growth = stats.cumulative(filled, date(2026, 12, 1), date(2026, 12, 31), stats.DAY)
    assert growth[-1][0].end == date(2026, 12, 31)



def test_發放排行按選到的那一欄排序(filled):
    """紅利與業績3% 的排名可能不同 —— 排序要跟著下拉選的那一欄走。"""
    rows = stats.payout_ranking(filled, date(2026, 12, 1), date(2026, 12, 31), "bonus")
    # 只有合約 1 那一列有紅利（台幣 40,000 ÷ 31）；合約 2 那列沒填，是 0 不是消失
    assert rows[0].name == "陳○明"
    assert rows[0].amount == round(40_000 * USD / 31)   # 換匯四捨五入，不是無條件捨去
    assert [r.amount for r in rows] == sorted((r.amount for r in rows), reverse=True)


def test_發放排行換一欄就換一組數字(filled):
    """同一段期間，紅利與業績3% 是兩組數字，不能回同一份。"""
    span = (date(2026, 12, 1), date(2026, 12, 31))
    bonus = stats.payout_ranking(filled, *span, "bonus")
    perf = stats.payout_ranking(filled, *span, "bonus_3pct")
    assert sum(r.amount for r in bonus) != sum(r.amount for r in perf)


def test_發放排行的未關聯自己一列(filled):
    """跟客戶排行同一條規矩：等人處理的錢不藏進彙總列。"""
    rows = stats.payout_ranking(filled, date(2026, 12, 1), date(2026, 12, 31), "bonus")
    assert [r.name for r in rows].count("未關聯") <= 1



# ── 頁面 ────────────────────────────────────────────────────────────
def login(client, username="robert", password="correct-horse-battery"):
    return client.post("/login", data={"username": username, "password": password},
                       follow_redirects=False)


def test_沒登入看不到統計頁(client):
    res = client.get("/stats", follow_redirects=False)
    assert res.status_code in (302, 303)


def test_統計頁七張卡都畫出來(client, user, filled):
    login(client)
    res = client.get("/stats")
    assert res.status_code == 200
    body = res.text
    for title in ("期間總計", "期間流量與剩餘金額", "出金組成", "月度入出金對比",
                  "客戶排行", "累積成長", "客戶發放排行"):
        assert title in body
    # 六張圖 + 每張卡一組日期欄位
    assert body.count("<svg") == 6
    assert body.count('class="rangepick"') == 7


def test_每張卡各帶各的期間(client, user, filled):
    """flows 看 12 月、ranking 看 11 月 —— 兩張卡的日期欄位要各停各的。"""
    login(client)
    res = client.get("/stats?flows.from=2026-12-01&flows.to=2026-12-31"
                     "&ranking.from=2026-11-01&ranking.to=2026-11-30")
    body = res.text
    assert 'value="2026-12-31"' in body and 'value="2026-11-30"' in body
    # 11 月沒有任何進出，排行那張要說出來而不是畫一張空圖
    assert "這段期間沒有任何進出。" in body


def test_只重畫一張卡(client, user, filled):
    login(client)
    res = client.get("/stats/panel/ranking?from=2026-12-01&to=2026-12-31")
    assert res.status_code == 200
    assert "陳○明" in res.text
    # partial 不帶整頁的外框
    assert "<nav" not in res.text and "期間流量與剩餘金額" not in res.text


def test_起訖日反了會講出來(client, user, filled):
    login(client)
    res = client.get("/stats/panel/flows?from=2026-12-31&to=2026-12-01")
    assert "起訖日反了" in res.text
    assert "<svg" not in res.text


def test_未涵蓋的那一段標成未知(client, user, filled):
    """12/18 之後還沒產週表 —— 畫面要講出來，不能讓人以為那幾天沒發錢。"""
    login(client)
    res = client.get("/stats/panel/flows?from=2026-12-01&to=2026-12-31")
    assert "尚未產生週表" in res.text
    assert "12/19 起尚未產生週表" in res.text


def test_匯率換不回來的列在畫面上講出來(client, user, filled):
    filled.add(payout(1, date(2026, 12, 17), subtotal=50_000, fx="HKD7.83651"))
    filled.commit()
    login(client)
    res = client.get("/stats/panel/kpi?from=2026-12-01&to=2026-12-31")
    assert "1 列週表的匯率換不回美元" in res.text


def test_沒有資料也畫得出來(client, user):
    """空資料庫不該 500 —— 新環境第一次打開就是這個樣子。"""
    login(client)
    res = client.get("/stats")
    assert res.status_code == 200
    assert "這段期間沒有任何進出。" in res.text


def test_累積成長預設吃全部資料(client, user, filled):
    """它要看的是長期趨勢；切成一個月只剩一小段斜線（spec 2026-12-30）。"""
    login(client)
    res = client.get("/stats")
    body = res.text
    assert "累積成長" in body
    # 第一張合約是 12/02，不是其他卡的 12/01
    assert 'id="growth-from" class="from" value="2026-12-02"' in body


def test_首頁就是統計頁(client, user):
    res = client.get("/", follow_redirects=False)
    assert res.headers["location"] == "/stats"


# ─── 非美元入金（總表的 'HK30'）────────────────────────────────────────

def test_金額不是美元的列不算成零入金(filled):
    """'HK30' 是港幣，倍數只有 Eda 知道。猜一個數字比不算更糟，但不能靜悄悄。"""
    filled.add(Contract(id=4, buy_account="50004", trade_date=date(2026, 12, 17),
                        amount_usd=None, amount_raw="HK30"))
    filled.commit()
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert total.unpriced == 1
    assert total.inflow == 200_000 * USD   # 沒有被當成 0 混進來
    assert total.contracts == 3            # 算不出錢的列不進「N 張合約進場」


def test_人工指定的美元金額會被算進入金(filled):
    filled.add(Contract(id=4, buy_account="50004", trade_date=date(2026, 12, 17),
                        amount_usd=None, amount_raw="HK30",
                        override_amount_usd=30_000 * USD))
    filled.commit()
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert total.inflow == 230_000 * USD
    assert total.unpriced == 0
    assert total.contracts == 4


def test_人工指定蓋過檔案裡的金額(filled):
    """兩個都有值時以人工指定為準 —— 與匯率的 override 同一條規則。"""
    contract = filled.get(Contract, 1)
    contract.override_amount_usd = 1_000 * USD
    filled.commit()
    total = stats.summary(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert total.inflow == 101_000 * USD   # 100,000 那列換成 1,000


def test_排行用的也是人工指定後的金額(filled):
    contract = filled.get(Contract, 1)
    contract.override_amount_usd = 1_000 * USD
    filled.commit()
    rows = stats.ranking(filled, date(2026, 12, 1), date(2026, 12, 31))
    assert {r.code: r.inflow for r in rows}["BKS-AAA111"] == 1_000 * USD


def test_沒定價的列在畫面上講出來(client, user, filled):
    """少一筆錢又說不出少了什麼，比數字不對還難查。"""
    filled.add(Contract(id=4, buy_account="50004", trade_date=date(2026, 12, 17),
                        amount_usd=None, amount_raw="HK30"))
    filled.commit()
    login(client)
    res = client.get("/stats/panel/kpi?from=2026-12-01&to=2026-12-31")
    assert "1 列的金額不是美元" in res.text
    assert "HK30" in res.text


def test_發放排行換一欄就換一張圖(client, user, filled):
    """partial 只回圖（下拉本身留在卡頭不重畫），所以驗的是圖裡的數字換了。"""
    login(client)
    span = "from=2026-12-01&to=2026-12-31"
    bonus = client.get(f"/stats/panel/payouts?{span}&show=bonus").text
    perf = client.get(f"/stats/panel/payouts?{span}&show=bonus_3pct").text
    assert "紅利" in bonus and "業績3%" in perf
    assert bonus != perf


def test_發放排行的選擇寫得回網址(client, user, filled):
    """重整要回到同一個畫面：選到的那一欄要被標成 selected。"""
    login(client)
    body = client.get("/stats?payouts.show=bonus_3pct").text
    assert 'value="bonus_3pct" selected' in body
    # 沒帶參數時預設紅利
    assert 'value="bonus" selected' in client.get("/stats").text


def test_左上角的站名連回首頁(client, user, filled):
    """首頁是統計頁，站名就該連到那裡 —— 連回匯入紀錄是改首頁之前的舊行為。"""
    login(client)
    body = client.get("/contracts").text
    assert '<a class="brand" href="/">' in body
