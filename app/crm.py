"""CRM 批次出入金的欄位格式與驗證規則。

純函式：輸入基本型別，輸出 Movement 或 bytes。不碰 DB、不碰 FastAPI，
與 app/money.py、app/exporting.py 同一個定位。

欄位順序、允許值、編碼都照 CRM 給的範本，不加額外欄位 —— CRM 的解析器
吃的是位置與欄名，多一欄就可能整批退回。

兩個值目前是我方指定而非 CRM 確認過的，CRM 回覆後要回來改這裡：
principal_channel 固定 profit（完整允許值未回覆），以及 amount 固定兩位小數
（CRM 的小數位要求未回覆）。
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from openpyxl import Workbook

from app.money import format_usd

# 範本的欄位與順序，不增不減
CSV_COLUMNS = (
    "direction", "target", "user_email", "account_number",
    "amount", "principal_channel", "note",
)

CREDIT = "credit"
DEBIT = "debit"
DIRECTIONS = frozenset({CREDIT, DEBIT})

WALLET = "wallet"
TRADING = "trading"
TARGETS = frozenset({WALLET, TRADING})

# 已知合法值。usdt / third_party 來自範本，profit 是 Robert 指定目前固定要填的值。
# CRM 回覆完整清單前，這份清單寧可寬一點 —— 清單不齊時擋掉合法資料，
# 比放行一個沒見過的值更麻煩（需求第 6 節的欄位規則）。
CHANNELS = frozenset({"profit", "usdt", "third_party"})
DEFAULT_CHANNEL = "profit"

# 金額可以取週表的哪一欄，以及寫進 note 的名稱
AMOUNT_FIELDS = {
    "subtotal": "小計",
    "mt_debit": "MT扣帳",
    "bonus": "紅利",
    "bonus_7day": "7 日內紅利",
    "bonus_3pct": "三趴紅利",
    "entry_cost": "進場耗損",
}
DEFAULT_AMOUNT_FIELD = "subtotal"


@dataclass(frozen=True)
class Movement:
    """CSV 的一列。

    amount_micros 永遠是正數 —— 方向由 direction 表示，不用負數（需求第 6 節）。
    轉換在 from_amount 做完，之後就不該再有負數流進來。
    """

    direction: str
    target: str
    user_email: str
    account_number: str
    amount_micros: int
    principal_channel: str
    note: str

    @property
    def amount(self) -> str:
        """寫進 CSV 的金額字串。走 Decimal，不經過 float。"""
        return format_usd(self.amount_micros)

    def as_row(self) -> list[str]:
        return [
            self.direction, self.target, self.user_email, self.account_number,
            self.amount, self.principal_channel, self.note,
        ]


def from_amount(
    *,
    amount_micros: int,
    account_number: str | None,
    period_start: date | None,
    period_end: date | None,
    field: str,
    channel: str = DEFAULT_CHANNEL,
) -> Movement:
    """把週表的一個金額轉成一列出入金。

    正數進帳、負數出帳，CSV 一律出絕對值。target 目前固定 trading：
    現有資料只有交易帳號，沒有任何 email 來源，wallet 列產不出來。
    """
    direction = CREDIT if amount_micros >= 0 else DEBIT
    label = AMOUNT_FIELDS.get(field, field)
    period = (
        f"{period_start}~{period_end} " if period_start and period_end else ""
    )
    return Movement(
        direction=direction,
        target=TRADING,
        user_email="",
        account_number=(account_number or "").strip(),
        amount_micros=abs(amount_micros),
        principal_channel=channel,
        note=f"{period}{label}",
    )


def validate(movement: Movement) -> list[str]:
    """逐列檢查，回傳這一列所有不合格的原因。

    一次回傳全部而不是遇到第一個就停：操作者要的是「這列到底哪裡不對」，
    一次修完比來回五趟快。
    """
    problems: list[str] = []

    if movement.direction not in DIRECTIONS:
        problems.append(f"direction 不合法：{movement.direction!r}")
    if movement.target not in TARGETS:
        problems.append(f"target 不合法：{movement.target!r}")

    # 二選一：wallet 填 email、帳號留空；trading 填帳號、email 留空
    has_email = bool(movement.user_email.strip())
    has_account = bool(movement.account_number.strip())
    if movement.target == WALLET and not has_email:
        problems.append("target 是 wallet，user_email 必填")
    if movement.target == TRADING and not has_account:
        problems.append("target 是 trading，account_number 必填")
    if has_email and has_account:
        problems.append("user_email 與 account_number 只能擇一")

    if movement.amount_micros <= 0:
        problems.append("amount 必須是正數")
    elif Decimal(movement.amount) == 0:
        # micros 是正的，但量化到分之後變成 0.00 —— 這列進了檔，CRM 會收到
        # 一筆 0 元入金，而且 CSV 的金額加總會跟批次總額對不起來
        problems.append(
            f"amount 不足一分錢（{movement.amount_micros} micros），寫進 CSV 會變成 0.00"
        )

    # 可不填；有填時值要合法
    if movement.principal_channel and movement.principal_channel not in CHANNELS:
        problems.append(f"principal_channel 不合法：{movement.principal_channel!r}")

    return problems


def validate_all(movements: list[Movement]) -> list[tuple[int, Movement, list[str]]]:
    """回傳有問題的列：(第幾筆, 內容, 原因清單)。

    從 1 起算的是「第幾筆資料」，不是 CSV 的行號 —— CSV 第 1 行是標頭，
    所以第 1 筆資料在檔案裡是第 2 行。畫面上一律講「第 N 筆」。
    """
    found = []
    for index, movement in enumerate(movements, start=1):
        problems = validate(movement)
        if problems:
            found.append((index, movement, problems))
    return found


def to_csv(movements: list[Movement]) -> bytes:
    """UTF-8 不帶 BOM（需求第 6 節）。

    刻意不是 app/exporting.py 那個 to_csv —— 那份給人用 Excel 開，帶 BOM；
    這份要給 CRM 的解析器吃，帶了 BOM 第一個欄名會變成 \\ufeffdirection。

    引號交給 csv 模組處理：備註含逗號時自動包雙引號，就是標準 CSV 規則。
    """
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for movement in movements:
        writer.writerow(movement.as_row())
    return buf.getvalue().encode("utf-8")


def to_xlsx(movements: list[Movement]) -> bytes:
    """同樣七欄的 Excel，給人核對用。

    單一工作表、不依紅利日分頁：這份的意義是「跟上傳 CRM 的那個檔逐列對得上」，
    分頁會破壞列的對應關係。金額維持文字，與 CSV 完全一致 —— 存成數字的話
    Excel 會把 100.00 顯示成 100，對帳的人就得自己想那是不是同一個數。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "crm"
    ws.append(list(CSV_COLUMNS))
    for movement in movements:
        ws.append(movement.as_row())
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
