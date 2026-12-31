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
from app.stats import DAY, Bucket, ClientFlow, ClientPart, Flow

# 卡片在格線上佔幾欄就用哪個寬度。viewBox 會等比縮放，用錯寬度不會變形，
# 但字會跟著縮 —— 1132 的圖塞進 4 欄卡，11px 的刻度會縮成 4px
W = 1132          # 整列
W23 = 740         # 8 欄
NARROW = 554      # 6 欄（並排兩張）
W13 = 360         # 4 欄
ML, MR = 64, 16   # 左右留白：左邊放 y 軸刻度

# 候選值比 1/2/5 細，是為了讓刻度落在讀得出來的數字上（200K 而不是 1.12M）
NICE = (1, 1.5, 2, 2.5, 3, 4, 5, 6, 8, 10)


# ── 格式 ────────────────────────────────────────────────────────────
def money(micros: int) -> str:
    """$1,234 —— 統計圖上的錢不印小數，差一塊錢看不出圖形差異。"""
    value = from_micros(int(micros))
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.0f}"


def short(micros: float) -> str:
    """軸刻度：200K / 2.40M / 1.5K / 600 / 0

    千元以下不加 K：發放排行那種幾百塊的刻度，除以 1000 取整會整排印成「0K」。
    一萬以下留一位小數，不然 1,500 與 2,400 都會變成「2K」，同一支軸上出現
    兩個一樣的刻度。
    """
    value = from_micros(int(micros))
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    a = abs(value)
    if a >= 1_000_000:
        return f"{sign}{a / 1_000_000:.2f}M"
    if a < 1000:
        return f"{sign}{a:.0f}"
    if a < 10_000:
        return f"{sign}{f'{a / 1000:.1f}'.rstrip('0').rstrip('.')}K"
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
def bar(x: float, w: float, base: float, tip: float, r: float = 6) -> str:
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


def hbar(y: float, h: float, base: float, tip: float, r: float = 6) -> str:
    """橫向長條，圓角在右端。"""
    if tip - base < 0.5:
        return ""
    r = min(r, h / 2, tip - base)
    return (f"M{base:.1f},{y:.1f} H{tip - r:.1f} Q{tip:.1f},{y:.1f} {tip:.1f},{y + r:.1f} "
            f"V{y + h - r:.1f} Q{tip:.1f},{y + h:.1f} {tip - r:.1f},{y + h:.1f} "
            f"H{base:.1f} Z")



def smooth(pts: list[tuple[float, float]]) -> str:
    """把折點串成平滑曲線（Fritsch–Carlson 單調三次樣條）。

    不用 Catmull-Rom：它會過衝，而累積曲線只會往上 —— 畫出一個向下的凸起
    等於憑空捏造一次回檔，那是圖在說謊，不是圖比較好看。
    """
    n = len(pts)
    if n < 2:
        return ""
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if n == 2:
        return f"M{xs[0]:.1f},{ys[0]:.1f} L{xs[1]:.1f},{ys[1]:.1f}"

    d = [(ys[i + 1] - ys[i]) / (xs[i + 1] - xs[i]) if xs[i + 1] != xs[i] else 0.0
         for i in range(n - 1)]
    m = [d[0]] + [(d[i - 1] + d[i]) / 2 if d[i - 1] * d[i] > 0 else 0.0
                  for i in range(1, n - 1)] + [d[-1]]
    # 限幅：切線太陡就會在兩點之間衝過頭
    for i in range(n - 1):
        if d[i] == 0:
            m[i] = m[i + 1] = 0.0
            continue
        a, b = m[i] / d[i], m[i + 1] / d[i]
        if a * a + b * b > 9:
            t = 3 / math.sqrt(a * a + b * b)
            m[i], m[i + 1] = t * a * d[i], t * b * d[i]

    out = [f"M{xs[0]:.1f},{ys[0]:.1f}"]
    for i in range(n - 1):
        dx = (xs[i + 1] - xs[i]) / 3
        out.append(f"C{xs[i] + dx:.1f},{ys[i] + m[i] * dx:.1f} "
                   f"{xs[i + 1] - dx:.1f},{ys[i + 1] - m[i + 1] * dx:.1f} "
                   f"{xs[i + 1]:.1f},{ys[i + 1]:.1f}")
    return "".join(out)


def fade(gid: str, cls: str, top: float, bottom: float) -> str:
    """折線底下那片漸層。上濃下透，讓線本身還是視覺重點。"""
    return (f'<defs><linearGradient id="{gid}" x1="0" y1="{top}" x2="0" y2="{bottom}" '
            f'gradientUnits="userSpaceOnUse">'
            f'<stop offset="0" class="{cls} from"/><stop offset="1" class="{cls} to"/>'
            f'</linearGradient></defs>')


def _empty(message: str) -> str:
    return f'<p class="empty">{esc(message)}</p>'


# ── 圖 1：期間流量與剩餘金額（上下兩格共用 X 軸，不用雙軸）────────────
def flows(rows: list[tuple[Bucket, Flow]], balance: list[tuple[Bucket, int]],
          opening: int, covered: date | None, grain: str, w: float = W) -> str:
    if not rows:
        return _empty("這段期間沒有任何進出。")

    max_in = max((f.inflow for _, f in rows), default=0)
    max_out = max((f.outflow for _, f in rows), default=0)
    if not max_in and not max_out:
        return _empty("這段期間沒有任何進出。")

    pw = w - ML - MR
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

    s = [f'<svg viewBox="0 0 {w} {height}" width="100%" height="{height}" role="img" '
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
                     f'width="{w - MR - ux:.1f}" height="{hh}" fill="url(#hatch)"/>')
        # 靠右貼邊：放左上角會跟圖頂那個峰值數字疊在一起（未涵蓋區的左緣
        # 常常就在最高的那根附近）
        s.append(f'<text class="uncovered-label" x="{w - MR - 6}" y="{a_top + 13}" '
                 f'text-anchor="end">尚未產生週表</text>')

    s.append(grid_rows(a_lo, a_hi, a_top, a_h, [a_hi, a_hi / 2, 0, nice_round(a_lo * 0.6)]))
    steps = int(round((b_hi - b_lo) / b_step))
    s.append(grid_rows(b_lo, b_hi, b_top, b_h, [b_lo + b_step * i for i in range(steps + 1)]))
    s.append(f'<line class="zero" x1="{ML}" y1="{ay(0):.1f}" x2="{w - MR}" y2="{ay(0):.1f}"/>')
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
        path = smooth([(cx(i), ay(f.mt_debit)) for i, _, f in mt])
        s.append(f'<path class="s3-ring" d="{path}"/><path class="s3line" d="{path}"/>')
    for i, bucket, flow in mt:
        s.append(f'<circle class="s3-dot" cx="{cx(i):.1f}" cy="{ay(flow.mt_debit):.1f}" r="4" '
                 f'data-tip="{esc(f"{bucket.label}　MT扣帳 {money(flow.mt_debit)}")}"/>')

    if balance:
        index = {b.start: i for i, (b, _) in enumerate(rows)}
        pts = [(index[b.start], v) for b, v in balance]
        line = smooth([(cx(i), by(v)) for i, v in pts])
        if len(pts) > 1:
            floor = b_top + b_h
            s.append(fade("balfade", "balgrad", b_top, floor))
            s.append(f'<path class="balarea" fill="url(#balfade)" d="{line} '
                     f'L{cx(pts[-1][0]):.1f},{floor:.1f} L{cx(pts[0][0]):.1f},{floor:.1f} Z"/>')
        s.append(f'<path class="bal" d="{line}"/>')
        for (i, v), (bucket, _) in zip(pts, balance):
            s.append(f'<circle class="bal-hit" cx="{cx(i):.1f}" cy="{by(v):.1f}" r="9" '
                     f'data-tip="{esc(f"{bucket.label}　剩餘 {money(v)}")}"/>')
        li, lv = pts[-1]
        s.append(f'<circle class="bal-dot" cx="{cx(li):.1f}" cy="{by(lv):.1f}" r="4"/>')
        # 線尾貼著右邊界時金額改放點的正上方，往左塞會橫壓在餘額線上
        if cx(li) + 90 > w - MR:
            s.append(f'<text class="endlabel" x="{cx(li):.1f}" '
                     f'y="{max(by(lv) - 9, b_top + 2):.1f}" text-anchor="end">{money(lv)}</text>')
        else:
            s.append(f'<text class="endlabel" x="{cx(li) + 9:.1f}" '
                     f'y="{by(lv) + 4:.1f}">{money(lv)}</text>')

    # 選擇性直接標註：最大的那一筆入金與出金，不是每根都標
    def peak(i: int, value: int, y: float, up: bool) -> str:
        half, c = 40, cx(i)
        anchor = "start" if c - half < ML else "end" if c + half > w - MR else "middle"
        px = ML + 2 if anchor == "start" else w - MR - 2 if anchor == "end" else c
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
def breakdown(rows: list[tuple[Bucket, Flow]], w: float = NARROW) -> str:
    rows = [(b, f) for b, f in rows if f.outflow > 0]
    if not rows:
        return _empty("這段期間沒有出金 —— 週表還沒產到這裡，或本來就沒有發放。")

    pw = w - ML - MR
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

    s = [f'<svg viewBox="0 0 {w} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="每期出金組成">']
    s.append(grid_rows(lo, hi, top, h, [hi, hi * 2 / 3, hi / 3, 0, nice_round(lo * 0.7)],
                       ML, w - MR))
    s.append(f'<line class="zero" x1="{ML}" y1="{y(0):.1f}" x2="{w - MR}" y2="{y(0):.1f}"/>')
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

    path = smooth([(px, py) for px, py, _, _ in net_pts])
    s.append(f'<path class="net-ring" d="{path}"/><path class="net" d="{path}"/>')
    for px, py, label, value in net_pts:
        s.append(f'<circle class="net-dot" cx="{px:.1f}" cy="{py:.1f}" r="4.5" '
                 f'data-tip="{esc(f"{label}　實際出金 {money(value)}")}"/>')
    px, py, _, value = net_pts[-1]
    if px + 80 > w - MR:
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
def monthly(rows: list[tuple[Bucket, Flow]], w: float = W) -> str:
    if not rows:
        return _empty("這段期間沒有任何進出。")
    ml, mr = 56, 12
    pw = w - ml - mr
    slot = pw / len(rows)
    bw = max(3.0, min(13.0, (slot - 10) / 2))
    top, h = 22, 190
    axis_y = top + h + 18
    height = axis_y + 14
    hi = axis_top(max((f.inflow for _, f in rows), default=0) or 1, 4)

    def y(v):
        return top + h * (hi - v) / hi

    s = [f'<svg viewBox="0 0 {w} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="各月入金與出金">']
    s.append(grid_rows(0, hi, top, h, [hi, hi * 0.75, hi * 0.5, hi * 0.25, 0],
                       ml, w - mr))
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
    s.append(f'<line class="zero" x1="{ml}" y1="{y(0):.1f}" x2="{w - mr}" y2="{y(0):.1f}"/>')
    s.append("</svg>")
    return "".join(s)


# ── 圖 4：客戶排行（橫向並排雙長條）──────────────────────────────────
def ranking(rows: list[ClientFlow], w: float = W13) -> str:
    if not rows:
        return _empty("這段期間沒有任何進出。")
    ml, mr = 80, 92
    row, gap, top = 26, 6, 26
    height = top + len(rows) * (row + gap) + 10
    pw = w - ml - mr
    hi = axis_top(max((r.inflow for r in rows), default=0) or 1, 4)

    def x(v):
        return ml + pw * v / hi

    s = [f'<svg viewBox="0 0 {w} {height}" width="100%" height="{height}" role="img" '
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


# ── 圖 5：累積成長（兩條累積曲線，中間的落差就是剩餘金額）──────────────
def growth(rows: list[tuple[Bucket, int, int]], grain: str, w: float = W23) -> str:
    """累積入金與累積出金。填色的那塊面積＝剩餘金額，期末值標在線尾。

    跟圖①的餘額折線畫的是同一筆錢，這是刻意的重複（Robert 決定，2026-12-30
    「全部顯示」）：圖①看的是哪一天的進出造成轉折，這張看的是長得多快。
    """
    if not rows:
        return _empty("這段期間還沒有累積起來的進出。")
    # 出金含紅利（發出去的獲利），累積出金是可以超過累積入金的 —— 只看入金
    # 的話 y 軸裝不下出金線，整條會被畫到 viewBox 外面直接消失
    peak = max(max(cin, cout) for _, cin, cout in rows)
    if not peak:
        return _empty("這段期間還沒有累積起來的進出。")

    pw = w - ML - MR
    slot = pw / len(rows)
    top, h = 22, 210
    axis_y = top + h + 18
    height = axis_y + 16
    hi = axis_top(peak, 4)

    def y(v: float) -> float:
        return top + h * (hi - v) / hi

    def cx(i: int) -> float:
        return ML + slot * (i + 0.5)

    ins = [(cx(i), y(cin)) for i, (_, cin, _) in enumerate(rows)]
    outs = [(cx(i), y(cout)) for i, (_, _, cout) in enumerate(rows)]

    s = [f'<svg viewBox="0 0 {w} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="累積入金與累積出金，兩者的落差是剩餘金額">']
    s.append(grid_rows(0, hi, top, h, [hi * i / 4 for i in range(4, -1, -1)], ML, w - MR))
    s.append(f'<text class="panel-label" x="{ML}" y="{top - 7}">累積金額（US$）</text>')

    # 落差填色：入金線往右、出金線折回來，圍起來的就是剩餘
    up, back = smooth(ins), smooth(list(reversed(outs)))
    s.append(fade("gapfade", "gapgrad", top, top + h))
    s.append(f'<path class="gap" fill="url(#gapfade)" d="{up} L{back[1:]} Z"/>')
    s.append(f'<path class="s1line" d="{up}"/>')
    s.append(f'<path class="s2line" d="{smooth(outs)}"/>')

    # 整條直帶都吃得到游標：折線只有幾 px 寬，對著線瞄才看得到數字太難按
    for i, (bucket, cin, cout) in enumerate(rows):
        tip = (f"{bucket.label}　累積入金 {money(cin)}　累積出金 {money(cout)}"
               f"　剩餘 {money(cin - cout)}")
        s.append(f'<rect class="bal-hit" x="{cx(i) - slot / 2:.1f}" y="{top}" '
                 f'width="{slot:.1f}" height="{h}" data-tip="{esc(tip)}"/>')

    (lx, lyin), (_, lyout) = ins[-1], outs[-1]
    _, last_in, last_out = rows[-1]
    s.append(f'<circle class="s1-dot" cx="{lx:.1f}" cy="{lyin:.1f}" r="4"/>')
    s.append(f'<circle class="s2-dot" cx="{lx:.1f}" cy="{lyout:.1f}" r="4"/>')

    # 線尾一定貼著右邊界（最後一桶的中心離 w-MR 只有半個 slot），所以三個數字
    # 一律靠右對齊往上下散開，不往右邊塞
    rx = w - MR - 2
    y_in = max(lyin - 9, top + 11)
    y_out = min(lyout + 16, top + h - 2)
    # 累積是單調遞增的，所以線尾一定有一條頂到 top、標籤被夾在 top + 11；
    # 兩條線重合時下面那個要跟著讓開，不然兩個數字只差 5px
    if lyin <= lyout:
        y_out = max(y_out, y_in + 15)
    else:
        y_in = max(y_in, y_out + 15)
    s.append(f'<text class="endlabel" x="{rx}" y="{y_in:.1f}" '
             f'text-anchor="end">累積入金 {money(last_in)}</text>')
    s.append(f'<text class="endlabel" x="{rx}" y="{y_out:.1f}" '
             f'text-anchor="end">累積出金 {money(last_out)}</text>')
    # 落差夠厚才把「剩餘」塞進中間，不然三個數字會疊在一起
    if abs(lyout - lyin) >= 34:
        y_gap = (lyin + lyout) / 2 + 4
    else:
        # 落差薄的時候往上疊；但兩條線都貼著頂端時上面已經沒位子（兩個標籤
        # 都被夾到 top + 11），只能讓到最下面那行的下方
        y_top, y_bot = min(y_in, y_out), max(y_in, y_out)
        y_gap = y_top - 15 if y_top - 15 >= top + 11 else y_bot + 15
    s.append(f'<text class="endlabel strong" x="{rx}" y="{y_gap:.1f}" '
             f'text-anchor="end">剩餘 {money(last_in - last_out)}</text>')

    # 48 而不是 flows 的 24：這張的標籤是 MM/DD，flows 那張大多只印一個日號
    nth = every_nth(48, slot)
    for i, (bucket, _, _) in enumerate(rows):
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


# ── 圖 6：客戶發放排行（單一系列，看哪一欄由卡上的下拉決定）────────────
def payout_rank(rows: list[ClientPart], label: str, w: float = NARROW) -> str:
    """每位客戶拿到多少紅利／業績3%。單一系列，所以長條比客戶排行粗一倍。"""
    if not rows or not any(r.amount for r in rows):
        return _empty(f"這段期間沒有{label} —— 週表還沒產到這裡，或本來就沒有發放。")
    ml, mr = 96, 96
    row, gap, top = 22, 8, 26
    height = top + len(rows) * (row + gap) + 10
    pw = w - ml - mr
    hi = axis_top(max(r.amount for r in rows) or 1, 4)

    def x(v: float) -> float:
        return ml + pw * v / hi

    s = [f'<svg viewBox="0 0 {w} {height}" width="100%" height="{height}" role="img" '
         f'aria-label="每位客戶的{esc(label)}">']
    for frac in (0, 0.25, 0.5, 0.75, 1):
        xx = x(hi * frac)
        s.append(f'<line class="grid" x1="{xx:.1f}" y1="{top - 4}" x2="{xx:.1f}" '
                 f'y2="{height - 10}"/>')
        s.append(f'<text class="tick" x="{xx:.1f}" y="{top - 10}" '
                 f'text-anchor="middle">{short(hi * frac)}</text>')

    for i, r in enumerate(rows):
        ry = top + i * (row + gap)
        muted = "" if r.code else " muted"
        s.append(f'<text class="rowlabel{muted}" x="{ml - 10}" y="{ry + row / 2 + 4:.1f}" '
                 f'text-anchor="end">{esc(r.name)}</text>')
        s.append(f'<path class="s1" d="{hbar(ry, row, x(0), x(r.amount))}" '
                 f'data-tip="{esc(f"{r.name} {r.code}　{label} {money(r.amount)}")}"/>')
        # 0 不印數字：一整排 $0 貼在零線上看起來像畫壞了
        if r.amount:
            s.append(f'<text class="rowval" x="{x(r.amount) + 7:.1f}" '
                     f'y="{ry + row / 2 + 4:.1f}">{money(r.amount)}</text>')
    s.append(f'<line class="zero" x1="{ml}" y1="{top - 4}" x2="{ml}" y2="{height - 10}"/>')
    s.append("</svg>")
    return "".join(s)
