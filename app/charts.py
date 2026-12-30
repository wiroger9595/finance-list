"""統計頁的四張圖。純函式吐 SVG 字串 —— 不碰 DB、不碰 request。

在 server 端畫而不是丟 JSON 給瀏覽器算：同一組數字只有一份實作，畫面與之後
的匯出才不會各算各的（與 app/static/filters.js 開頭那段同一個理由）。

**金額一路用 Decimal。** 座標是像素、用 float 無所謂，但印出來的數字一律從
micros 經 Decimal 格式化 —— 財務數字經過 float 就會在某一位上對不起來。

軸的上下界依資料自己算：十二個月的量級差好幾倍，共用一組刻度的話小的月份會
被壓成貼著零線的一排細線。
"""

from __future__ import annotations

import math
from datetime import date
from html import escape

from app.money import from_micros
from app.stats import DAY, Bucket, ClientFlow, Flow

W = 1132          # 寬卡的內寬
ML, MR = 64, 16   # 左右留白：左邊放 y 軸刻度
NARROW = 554      # 並排的兩張窄卡

# 候選值比 1/2/5 細，是為了讓刻度落在讀得出來的數字上（200K 而不是 1.12M）
NICE = (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10)


# ── 格式 ────────────────────────────────────────────────────────────
def money(micros: int) -> str:
    """$1,234 —— 統計圖上的錢不印小數，差一塊錢看不出圖形差異。"""
    value = from_micros(int(micros))
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def short(micros: float) -> str:
    """軸刻度：200K / 2.40M / 0"""
    value = from_micros(int(micros))
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    a = abs(value)
    if a >= 1_000_000:
        return f"{sign}{a / 1_000_000:.2f}M"
    return f"{sign}{a / 1000:.0f}K"


def esc(value: object) -> str:
    return escape(str(value), quote=True)


# ── 軸 ──────────────────────────────────────────────────────────────
def nice_ceil(value: float) -> float:
    if value <= 0:
        return 0
    mag = 10 ** math.floor(math.log10(value))
    for m in NICE:
        if value <= m * mag * 1.0001:
            return m * mag
    return 10 * mag


def nice_round(value: float) -> float:
    if value == 0:
        return 0
    sign = -1 if value < 0 else 1
    a = abs(value)
    mag = 10 ** math.floor(math.log10(a))
    return sign * min(NICE, key=lambda m: abs(m * mag - a)) * mag


def axis_top(peak: float, parts: int) -> float:
    """格距先取成好看的數，上界才會是它的整數倍 —— 直接對最大值取整會得到 1.12M。"""
    return nice_ceil(peak / parts) * parts


def grid_rows(lo: float, hi: float, top: float, h: float, values,
              left: float = ML, right: float = W - MR) -> str:
    out = []
    for v in values:
        y = top + h * (hi - v) / (hi - lo)
        out.append(f'<line class="grid" x1="{left}" y1="{y:.1f}" x2="{right}" y2="{y:.1f}"/>')
        out.append(f'<text class="tick" x="{left - 8}" y="{y + 3.5:.1f}" '
                   f'text-anchor="end">{short(v)}</text>')
    return "".join(out)


def every_nth(min_gap: float, slot: float) -> int:
    """格子一多就隔幾格標一次，不然標籤會疊在一起。"""
    return max(1, math.ceil(min_gap / slot))


# ── SVG 基本件 ──────────────────────────────────────────────────────
def bar(x: float, w: float, base: float, tip: float, r: float = 4) -> str:
    """長條。圓角只在遠離基線的那一端（dataviz: 4px rounded data-ends）。"""
    h = abs(tip - base)
    if h < 0.5:
        return ""
    r = min(r, w / 2, h)
    if tip < base:   # 向上
        return (f"M{x:.1f},{base:.1f} V{tip + r:.1f} Q{x:.1f},{tip:.1f} {x + r:.1f},{tip:.1f} "
                f"H{x + w - r:.1f} Q{x + w:.1f},{tip:.1f} {x + w:.1f},{tip + r:.1f} "
                f"V{base:.1f} Z")
    return (f"M{x:.1f},{base:.1f} V{tip - r:.1f} Q{x:.1f},{tip:.1f} {x + r:.1f},{tip:.1f} "
            f"H{x + w - r:.1f} Q{x + w:.1f},{tip:.1f} {x + w:.1f},{tip - r:.1f} "
            f"V{base:.1f} Z")


def hbar(y: float, h: float, base: float, tip: float, r: float = 4) -> str:
    """橫向長條，圓角在右端。"""
    if tip - base < 0.5:
        return ""
    r = min(r, h / 2, tip - base)
    return (f"M{base:.1f},{y:.1f} H{tip - r:.1f} Q{tip:.1f},{y:.1f} {tip:.1f},{y + r:.1f} "
            f"V{y + h - r:.1f} Q{tip:.1f},{y + h:.1f} {tip - r:.1f},{y + h:.1f} "
            f"H{base:.1f} Z")


def _empty(message: str) -> str:
    return f'<p class="empty">{esc(message)}</p>'


# ── 圖 1：期間流量與剩餘金額（上下兩格共用 X 軸，不用雙軸）────────────
def flows(rows: list[tuple[Bucket, Flow]], balance: list[tuple[Bucket, int]],
          opening: int, covered: date | None, grain: str) -> str:
    if not rows:
        return _empty("這段期間沒有任何進出。")

    max_in = max((f.inflow for _, f in rows), default=0)
    max_out = max((f.outflow for _, f in rows), default=0)
    if not max_in and not max_out:
        return _empty("這段期間沒有任何進出。")

    pw = W - ML - MR
    slot = pw / len(rows)
    bw = max(2.0, min(15.0, slot - 6))
    a_top, a_h, b_top, b_h = 18, 190, 232, 96
    axis_y = b_top + b_h + 18
    height = axis_y + 16

    a_hi = axis_top(max_in, 2) if max_in else 1
    a_lo = -nice_ceil(max_out * 1.5) if max_out else -a_hi * 0.4

    bvals = [v for _, v in balance] or [opening]
    span = max(max(bvals) - min(bvals), abs(max(bvals)) * 0.02, 1)
    b_step = nice_ceil(span / 2.2)
    b_lo = math.floor((min(bvals) - span * 0.1) / b_step) * b_step
    b_hi = math.ceil((max(bvals) + span * 0.1) / b_step) * b_step

    def ay(v):
        return a_top + a_h * (a_hi - v) / (a_hi - a_lo)

    def by(v):
        return b_top + b_h * (b_hi - v) / (b_hi - b_lo)

    def cx(i):
        return ML + slot * (i + 0.5)

    s = [f'<svg viewBox="0 0 {W} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="每期入金、出金、MT扣帳與剩餘金額">']
    s.append('<defs><pattern id="hatch" width="7" height="7" patternTransform="rotate(45)" '
             'patternUnits="userSpaceOnUse">'
             '<line x1="0" y1="0" x2="0" y2="7" class="hatchline"/></pattern></defs>')

    # 未涵蓋區：灰底斜線，不是 0 —— 週表還沒產到那裡，出金是未知
    uncovered = next((i for i, (b, _) in enumerate(rows)
                      if covered is None or b.end > covered), None)
    if uncovered is not None:
        ux = ML + slot * uncovered
        for top, hh in ((a_top, a_h), (b_top, b_h)):
            s.append(f'<rect class="uncovered" x="{ux:.1f}" y="{top}" '
                     f'width="{W - MR - ux:.1f}" height="{hh}" fill="url(#hatch)"/>')
        # 靠右貼邊：放左上角會跟圖頂那個峰值數字疊在一起（未涵蓋區的左緣
        # 常常就在最高的那根附近）
        s.append(f'<text class="uncovered-label" x="{W - MR - 6}" y="{a_top + 13}" '
                 f'text-anchor="end">尚未產生週表</text>')

    s.append(grid_rows(a_lo, a_hi, a_top, a_h, [a_hi, a_hi / 2, 0, nice_round(a_lo * 0.6)]))
    steps = int(round((b_hi - b_lo) / b_step))
    s.append(grid_rows(b_lo, b_hi, b_top, b_h, [b_lo + b_step * i for i in range(steps + 1)]))
    s.append(f'<line class="zero" x1="{ML}" y1="{ay(0):.1f}" x2="{W - MR}" y2="{ay(0):.1f}"/>')
    s.append(f'<text class="panel-label" x="{ML}" y="{a_top - 5}">流量（US$）</text>')
    s.append(f'<text class="panel-label" x="{ML}" y="{b_top - 7}">剩餘金額（US$）</text>')

    for i, (bucket, flow) in enumerate(rows):
        x = cx(i) - bw / 2
        if flow.inflow:
            s.append(f'<path class="s1" d="{bar(x, bw, ay(0), ay(flow.inflow))}" '
                     f'data-tip="{esc(f"{bucket.label}　入金 {money(flow.inflow)}")}"/>')
        if flow.outflow:
            s.append(f'<path class="s2" d="{bar(x, bw, ay(0), ay(-flow.outflow))}" '
                     f'data-tip="{esc(f"{bucket.label}　出金 {money(flow.outflow)}")}"/>')

    # MT 扣帳：同一個刻度的折線（不是第二條軸），surface ring 壓在長條上
    mt = [(i, b, f) for i, (b, f) in enumerate(rows) if f.mt_debit]
    if len(mt) > 1:
        path = "M" + " L".join(f"{cx(i):.1f},{ay(f.mt_debit):.1f}" for i, _, f in mt)
        s.append(f'<path class="s3-ring" d="{path}"/><path class="s3line" d="{path}"/>')
    for i, bucket, flow in mt:
        s.append(f'<circle class="s3-dot" cx="{cx(i):.1f}" cy="{ay(flow.mt_debit):.1f}" r="4" '
                 f'data-tip="{esc(f"{bucket.label}　MT扣帳 {money(flow.mt_debit)}")}"/>')

    if balance:
        index = {b.start: i for i, (b, _) in enumerate(rows)}
        pts = [(index[b.start], v) for b, v in balance]
        s.append('<path class="bal" d="M' +
                 " L".join(f"{cx(i):.1f},{by(v):.1f}" for i, v in pts) + '"/>')
        for (i, v), (bucket, _) in zip(pts, balance):
            s.append(f'<circle class="bal-hit" cx="{cx(i):.1f}" cy="{by(v):.1f}" r="9" '
                     f'data-tip="{esc(f"{bucket.label}　剩餘 {money(v)}")}"/>')
        li, lv = pts[-1]
        s.append(f'<circle class="bal-dot" cx="{cx(li):.1f}" cy="{by(lv):.1f}" r="4"/>')
        # 線尾貼著右邊界時金額改放點的正上方，往左塞會橫壓在餘額線上
        if cx(li) + 90 > W - MR:
            s.append(f'<text class="endlabel" x="{cx(li):.1f}" '
                     f'y="{max(by(lv) - 9, b_top + 2):.1f}" text-anchor="end">{money(lv)}</text>')
        else:
            s.append(f'<text class="endlabel" x="{cx(li) + 9:.1f}" '
                     f'y="{by(lv) + 4:.1f}">{money(lv)}</text>')

    # 選擇性直接標註：最大的那一筆入金與出金，不是每根都標
    def peak(i: int, value: int, y: float, up: bool) -> str:
        half, c = 40, cx(i)
        anchor = "start" if c - half < ML else "end" if c + half > W - MR else "middle"
        px = ML + 2 if anchor == "start" else W - MR - 2 if anchor == "end" else c
        # 長條頂到天花板時標註沒地方站，會疊在「流量（US$）」上 —— 改放長條內側
        ty = y + 21 if up and y < a_top + 6 else y - 21 if not up and y > a_top + a_h - 6 else y
        return (f'<text class="peak" x="{px:.1f}" y="{ty:.1f}" '
                f'text-anchor="{anchor}">{money(value)}</text>')

    if max_in:
        top_in = max(range(len(rows)), key=lambda i: rows[i][1].inflow)
        s.append(peak(top_in, max_in, ay(max_in) - 7, True))
    if max_out:
        top_out = max(range(len(rows)), key=lambda i: rows[i][1].outflow)
        s.append(peak(top_out, max_out, ay(-max_out) + 14, False))

    nth = every_nth(24, slot)
    for i, (bucket, _) in enumerate(rows):
        if i % nth:
            continue
        label = (f"{bucket.start:%d}" if grain == DAY and len(rows) <= 31
                 else bucket.label.split("–")[0])
        s.append(f'<text class="tick" x="{cx(i):.1f}" y="{axis_y}" '
                 f'text-anchor="middle">{esc(label)}</text>')
    unit = {"day": "日", "week": "每週起始日"}.get(grain, "月")
    s.append(f'<text class="axis-title" x="{ML}" y="{axis_y + 15}">'
             f'{rows[0][0].start} ～ {rows[-1][0].end}（{unit}）</text>')
    s.append("</svg>")
    return "".join(s)


# ── 圖 2：出金組成（零線上下的發放項／扣項 + 淨額線）────────────────
def breakdown(rows: list[tuple[Bucket, Flow]]) -> str:
    rows = [(b, f) for b, f in rows if f.outflow > 0]
    if not rows:
        return _empty("這段期間沒有出金 —— 週表還沒產到這裡，或本來就沒有發放。")

    pw = W - ML - MR
    slot = pw / len(rows)
    bw = max(6.0, min(96.0, slot - min(48.0, slot * 0.45)))
    top, h = 24, 210
    axis_y = top + h + 20
    height = axis_y + 16
    hi = axis_top(max(f.parts[0] + f.parts[1] for _, f in rows), 3) or 1
    lo = -nice_ceil(max(f.parts[2] + f.parts[3] for _, f in rows) * 1.25) or -hi * 0.15

    def y(v):
        return top + h * (hi - v) / (hi - lo)

    def cx(i):
        return ML + slot * (i + 0.5)

    s = [f'<svg viewBox="0 0 {W} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="每期出金組成">']
    s.append(grid_rows(lo, hi, top, h, [hi, hi * 2 / 3, hi / 3, 0, nice_round(lo * 0.7)]))
    s.append(f'<line class="zero" x1="{ML}" y1="{y(0):.1f}" x2="{W - MR}" y2="{y(0):.1f}"/>')
    s.append(f'<text class="panel-label" x="{ML}" y="{top - 8}">'
             f'US$　零線上方為發放項、下方為扣項</text>')

    GAP = 2  # dataviz: 堆疊段之間留 2px surface gap，不描邊
    net_pts = []
    for i, (bucket, flow) in enumerate(rows):
        x = cx(i) - bw / 2
        base = y(0)
        for cls, value, name in (("s1", flow.parts[0], "紅利"), ("s2", flow.parts[1], "業績3%")):
            tip = base - (y(0) - y(value))
            s.append(f'<path class="{cls}" d="{bar(x, bw, base - GAP, tip)}" '
                     f'data-tip="{esc(f"{bucket.label}　{name} {money(value)}")}"/>')
            base = tip
        base = y(0)
        for cls, value, name in (("s3", flow.parts[2], "3%/3"), ("s4", flow.parts[3], "進場耗損")):
            tip = base + (y(-value) - y(0))
            s.append(f'<path class="{cls}" d="{bar(x, bw, base + GAP, tip)}" '
                     f'data-tip="{esc(f"{bucket.label}　{name} −{money(value)}")}"/>')
            base = tip
        net_pts.append((cx(i), y(flow.outflow), bucket.label, flow.outflow))

    path = "M" + " L".join(f"{px:.1f},{py:.1f}" for px, py, _, _ in net_pts)
    s.append(f'<path class="net-ring" d="{path}"/><path class="net" d="{path}"/>')
    for px, py, label, value in net_pts:
        s.append(f'<circle class="net-dot" cx="{px:.1f}" cy="{py:.1f}" r="4.5" '
                 f'data-tip="{esc(f"{label}　實際出金 {money(value)}")}"/>')
    px, py, _, value = net_pts[-1]
    if px + 80 > W - MR:
        s.append(f'<text class="endlabel" x="{px - 10:.1f}" y="{py + 4:.1f}" '
                 f'text-anchor="end">{money(value)}</text>')
    else:
        s.append(f'<text class="endlabel" x="{px + 10:.1f}" y="{py + 4:.1f}">{money(value)}</text>')

    nth = every_nth(86, slot)
    for i, (bucket, _) in enumerate(rows):
        if i % nth:
            continue
        s.append(f'<text class="tick" x="{cx(i):.1f}" y="{axis_y}" '
                 f'text-anchor="middle">{esc(bucket.label)}</text>')
    s.append("</svg>")
    return "".join(s)


# ── 圖 3：月度入出金對比（並排雙長條）────────────────────────────────
def monthly(rows: list[tuple[Bucket, Flow]]) -> str:
    if not rows:
        return _empty("這段期間沒有任何進出。")
    ml, mr = 56, 12
    pw = NARROW - ml - mr
    slot = pw / len(rows)
    bw = max(3.0, min(13.0, (slot - 10) / 2))
    top, h = 22, 190
    axis_y = top + h + 18
    height = axis_y + 14
    hi = axis_top(max((f.inflow for _, f in rows), default=0) or 1, 4)

    def y(v):
        return top + h * (hi - v) / hi

    s = [f'<svg viewBox="0 0 {NARROW} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="各月入金與出金">']
    s.append(grid_rows(0, hi, top, h, [hi, hi * 0.75, hi * 0.5, hi * 0.25, 0],
                       ml, NARROW - mr))
    s.append(f'<text class="panel-label" x="{ml}" y="{top - 7}">US$</text>')

    nth = every_nth(30, slot)
    for i, (bucket, flow) in enumerate(rows):
        c = ml + slot * (i + 0.5)
        s.append(f'<path class="s1" d="{bar(c - bw - 1, bw, y(0), y(flow.inflow))}" '
                 f'data-tip="{esc(f"{bucket.label}　入金 {money(flow.inflow)}")}"/>')
        s.append(f'<path class="s2" d="{bar(c + 1, bw, y(0), y(flow.outflow))}" '
                 f'data-tip="{esc(f"{bucket.label}　出金 {money(flow.outflow)}")}"/>')
        if i % nth == 0:
            s.append(f'<text class="tick" x="{c:.1f}" y="{axis_y}" '
                     f'text-anchor="middle">{esc(bucket.label)}</text>')
    s.append(f'<line class="zero" x1="{ml}" y1="{y(0):.1f}" x2="{NARROW - mr}" y2="{y(0):.1f}"/>')
    s.append("</svg>")
    return "".join(s)


# ── 圖 4：客戶排行（橫向並排雙長條）──────────────────────────────────
def ranking(rows: list[ClientFlow]) -> str:
    if not rows:
        return _empty("這段期間沒有任何進出。")
    ml, mr = 80, 92
    row, gap, top = 26, 6, 26
    height = top + len(rows) * (row + gap) + 10
    pw = NARROW - ml - mr
    hi = axis_top(max((r.inflow for r in rows), default=0) or 1, 4)

    def x(v):
        return ml + pw * v / hi

    s = [f'<svg viewBox="0 0 {NARROW} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="客戶入金與出金排行">']
    for frac in (0, 0.25, 0.5, 0.75, 1):
        xx = x(hi * frac)
        s.append(f'<line class="grid" x1="{xx:.1f}" y1="{top - 4}" x2="{xx:.1f}" '
                 f'y2="{height - 10}"/>')
        s.append(f'<text class="tick" x="{xx:.1f}" y="{top - 10}" '
                 f'text-anchor="middle">{short(hi * frac)}</text>')

    bh = (row - 2) / 2
    for i, r in enumerate(rows):
        ry = top + i * (row + gap)
        muted = "" if r.code else " muted"
        s.append(f'<text class="rowlabel{muted}" x="{ml - 10}" y="{ry + row / 2 + 4:.1f}" '
                 f'text-anchor="end">{esc(r.name)}</text>')
        s.append(f'<path class="s1" d="{hbar(ry, bh, x(0), x(r.inflow))}" '
                 f'data-tip="{esc(f"{r.name} {r.code}　入金 {money(r.inflow)}")}"/>')
        s.append(f'<path class="s2" d="{hbar(ry + bh + 2, bh, x(0), x(r.outflow))}" '
                 f'data-tip="{esc(f"{r.name} {r.code}　出金 {money(r.outflow)}")}"/>')
        # 0 不印數字：一整排 $0 貼在零線上，看起來像畫壞了
        if r.inflow:
            s.append(f'<text class="rowval" x="{x(r.inflow) + 7:.1f}" '
                     f'y="{ry + bh - 1:.1f}">{money(r.inflow)}</text>')
        if r.outflow:
            s.append(f'<text class="rowval muted" x="{x(r.outflow) + 7:.1f}" '
                     f'y="{ry + row - 2:.1f}">{money(r.outflow)}</text>')
    s.append(f'<line class="zero" x1="{ml}" y1="{top - 4}" x2="{ml}" y2="{height - 10}"/>')
    s.append("</svg>")
    return "".join(s)
