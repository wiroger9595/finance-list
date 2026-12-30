"""金額一律以整數 micro-USD 存放，永遠不經過 float。

財務資料用 float 會在加總時累積誤差，對帳就再也對不起來；SQLite 又沒有
decimal 型別，所以統一在 DB 存 INTEGER（1 USD = 1_000_000 micros），
運算與解析階段用 Decimal，只有輸出給人看時才格式化成字串。
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

MICROS_PER_USD = 1_000_000
_SCALE = Decimal(MICROS_PER_USD)

# 原始資料常見的雜訊：千分位逗號、貨幣符號、全形空白、前後空白
_NOISE = re.compile(r"[,\s　$＄]|USD", re.IGNORECASE)
# 會計格式的負數：(1,234.56)
_PARENS = re.compile(r"^\((.*)\)$")


class MoneyError(ValueError):
    """金額無法解析，或精度超出 micro-USD 能表示的範圍。"""


def _to_decimal(value: object) -> Decimal:
    """把原始資料裡的金額洗成 Decimal。不做精度判斷，那是呼叫端的決定。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        raise MoneyError("金額為空")

    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int) and not isinstance(value, bool):
        dec = Decimal(value)
    elif isinstance(value, float):
        # float 進到這裡就已經失真了，擋掉比默默接受安全
        raise MoneyError(f"金額不接受 float（{value!r}），請用字串或 Decimal")
    else:
        text = _NOISE.sub("", str(value))
        negated = _PARENS.match(text)
        if negated:
            text = "-" + negated.group(1)
        try:
            dec = Decimal(text)
        except InvalidOperation as exc:
            raise MoneyError(f"金額無法解析：{value!r}") from exc

    if not dec.is_finite():
        raise MoneyError(f"金額不是有限數值：{value!r}")
    return dec


def to_micros(value: object) -> int:
    """把原始資料裡的金額轉成整數 micros。

    超過 6 位小數時直接報錯而不是四捨五入 —— 悄悄捨去精度在對帳時會變成
    查不出來的幾分錢差額。真的需要進位的地方（例如 cent 帳戶換算）由呼叫端
    明確呼叫 quantize_micros 或 to_micros_rounded。
    """
    scaled = _to_decimal(value) * _SCALE
    if scaled != scaled.to_integral_value():
        raise MoneyError(f"金額精度超過 6 位小數：{value!r}")
    return int(scaled)


def to_micros_rounded(value: object) -> int:
    """同樣的清洗，但超過 6 位小數時四捨五入而不報錯。

    給匯入用。Excel 的數值儲存格經 openpyxl 出來是 float，86913 會變成
    86912.99999999999 —— 那不是真的精度，是 float 的表示誤差，可是到了這裡
    只剩一個 11 位小數的字串，分辨不出來。匯入是唯一會吃到這種雜訊的入口，
    所以放寬只放在這條路上，其他呼叫端的 to_micros 維持嚴格。
    """
    return quantize_micros(_to_decimal(value))


def quantize_micros(value: Decimal, rounding: str = "ROUND_HALF_UP") -> int:
    """明確指定進位方式的轉換，給換算（例如 cent 帳戶）用。"""
    return int((value * _SCALE).to_integral_value(rounding=rounding))


def from_micros(micros: int) -> Decimal:
    """轉回 Decimal，供計算與比對用。"""
    return Decimal(micros) / _SCALE


def format_usd(micros: int, places: int = 2) -> str:
    """輸出給人看或寫進 CSV/Excel 的固定小數位字串。

    places 固定由呼叫端指定，確保同一份報表每一格的小數位一致。
    """
    quant = Decimal(1).scaleb(-places)
    return str(from_micros(micros).quantize(quant))


def format_twd(micros: int) -> str:
    """台幣照 Excel 的規矩：有小數就印小數，沒有就是整數。

    總表的紅利與 3%/3 公式包著 ROUND，那兩欄本來就是整數；業績3% 與進場耗損
    沒有（見 weekly._exact），Eda 的週表上就印成 4963.5。

    不固定小數位、也不四捨五入到元：四捨五入的話，畫面上各列小計加起來會跟
    合計那一格差一塊錢（兩邊各自進位），而對帳正是這份報表存在的理由。

    與 format_usd 分開命名，是因為同一張週表裡紅利是台幣、MT 扣帳是美元 ——
    用錯 filter 會在畫面上變成另一種幣別。
    """
    # normalize() 把 550384.000000 收成 5.50384E+5，f 格式再把它攤回一般寫法
    return f"{from_micros(micros).normalize():f}"
