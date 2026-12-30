"""把 Excel/CSV 讀成逐列的文字值，不做任何型別判斷。

輸入是 bytes 不是檔案路徑：上傳的內容直接進 DB（見 models.ImportFile），
中途不落地成磁碟檔，所以這裡也沒有路徑可以拿。

刻意不用 pandas：整欄型別推斷會把帳號 0012345 吃成數字、把金額變成 float，
而且出錯時指不出是哪一列。這裡一律輸出字串，型別轉換全部留給 mapper，
原始列號也原樣帶著走，錯誤訊息才能叫使用者「去看第 37 列」。
"""

from __future__ import annotations

import csv
import io
import string
from collections import Counter
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from openpyxl import load_workbook

# Eda 可能從不同系統匯出，UTF-8 之外最常見的是繁中 Windows 的 cp950
CSV_ENCODINGS = ("utf-8-sig", "cp950", "utf-8")


class ParserError(Exception):
    """整個檔案讀不下去（格式錯、標題列缺失、工作表不存在）。"""


@dataclass(frozen=True)
class ParsedRow:
    row_number: int  # 原檔列號，1-based，含標題列
    values: dict[str, str | None]


@dataclass
class ParseResult:
    columns: list[str]
    rows: list[ParsedRow]
    blank_rows_skipped: int
    # 超出標題欄數而被捨棄的非空儲存格數。> 0 幾乎都代表 header_row 設錯了
    cells_dropped: int = 0
    # 實際讀的工作表名稱。批次頁靠它講得出這批是從哪一張表讀的
    sheet_name: str | None = None


def _cell_to_text(value: object) -> str | None:
    """統一轉成字串，且不經過 float。

    openpyxl 讀 xlsx 的數字一定是 int/float，100.50 會變成 100.5 這個 double。
    repr() 給的是最短往返表示，Decimal(repr(x)) 剛好還原使用者在 Excel 裡
    看到的那個數，再轉成字串交給下游，就不會把 IEEE754 的誤差帶進金額。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float):
        # format(..., "f") 而不是 str()：str 會輸出科學記號，長帳號會變成
        # "1E+20"、小額會變成 "1E-7"，兩種都會讓下游轉換拿到錯的東西
        return format(Decimal(repr(value)), "f")
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat(sep=" ")
    if isinstance(value, (date, time)):
        return value.isoformat()
    text = str(value).strip()
    return text or None


def _dedupe_headers(headers: list[str]) -> list[str]:
    """重複的欄名依出現順序加上 A/B/C… 尾碼。

    重複欄名本身會讓對照不明確——設定裡寫「帳 號」時系統無從得知指的是哪一欄。
    以前的做法是整個檔案擋掉，但 W 專案範本就是兩個「帳 號」（左買入右賣出），
    擋掉等於這類檔案永遠進不來。改成機械式去歧義：位置固定，語意交給
    FieldMapping 表達，parser 不認識「買入/賣出」這種業務概念。

    重複的每一個都加尾碼，第一個也不例外——留成「帳 號」/「帳 號B」的話看起來
    像漏字，而且無法一眼看出它是一組的。

    同名超過 26 個時整組改用序號而不是接著排字母，避免 A…Z 之後要定義
    AA、AB 這種沒人記得住的規則。
    """
    counts = Counter(headers)
    used: dict[str, int] = {}
    out: list[str] = []
    for name in headers:
        total = counts[name]
        if total == 1:
            out.append(name)
            continue
        nth = used.get(name, 0)
        used[name] = nth + 1
        if total <= len(string.ascii_uppercase):
            out.append(f"{name}{string.ascii_uppercase[nth]}")
        else:
            out.append(f"{name}{nth + 1}")
    return out


def _last_filled_column(rows: Sequence[Sequence[object]]) -> int:
    """資料列最右邊那個有值的欄位，1-based。全空回 0。"""
    width = 0
    for cells in rows:
        for idx in range(len(cells) - 1, width - 1, -1):
            if _cell_to_text(cells[idx]) is not None:
                width = idx + 1
                break
    return width


def _normalize_headers(raw_headers: list[object], data_width: int = 0) -> list[str]:
    """標題列轉成欄名。沒寫欄名但下面有資料的尾欄要留著。

    留尾欄是為了總表的合約帳號（Z 欄）與備註：第 3 列的欄名只寫到 Y，後面
    幾欄照樣逐列有值。砍掉的話它們在對照頁上連選都選不到，整欄無聲消失。

    兩道限制，免得每個檔案尾端的空欄都冒出來變成選不到的欄位：

    1. **不超過標題列自己的格數**。CSV 的標題列就是那幾格，資料列比它長是
       截斷，`cells_dropped` 要照報；xlsx 的每一列都被補齊到工作表寬度，所以
       補得出來的只有 Excel 認定有內容的範圍。
    2. **標題列要從第一欄起連續有名字**。開頭就缺欄名的那不是標題列，是
       header_row 設錯了（對總表用 header_row=1 就是這樣）—— 那種情況要讓
       後面的欄位繼續被算進 cells_dropped 大聲報出來，不是默默補上代號。
    """
    headers = [(_cell_to_text(h) or "").strip() for h in raw_headers]
    named = [idx for idx, name in enumerate(headers) if name]
    if not named:
        raise ParserError("找不到標題列（第一列是空的）")

    keep = named[-1] + 1
    if named == list(range(keep)):
        keep = max(keep, min(data_width, len(headers)))
    headers = headers[:keep]

    for idx, name in enumerate(headers):
        if not name:
            # 中間的空欄名給個穩定代號，不讓它跟其他空欄撞在一起
            headers[idx] = f"(未命名欄位 {idx + 1})"
    return _dedupe_headers(headers)


def _rows_from_matrix(
    headers: list[str], body: Iterator[tuple[int, list[object]]]
) -> tuple[list[ParsedRow], int, int]:
    """回傳 (列, 跳過的空白列數, 被捨棄的非空儲存格數)。

    第三個值是為了不要安靜吃掉資料：超出標題欄數的儲存格一律被截掉，標題列
    一旦設錯（例如對總表用 header_row=1），後面所有欄位就這樣無聲消失，解析
    還會回報成功。只有空白儲存格不計——Excel 尾端拖著空欄是常態。
    """
    rows: list[ParsedRow] = []
    blank = 0
    dropped = 0
    for row_number, raw_cells in body:
        cells = [_cell_to_text(c) for c in raw_cells]
        if not any(c for c in cells):
            # 尾端空列是 Excel 常態，不是資料錯誤，但要回報跳過幾列
            blank += 1
            continue
        if len(cells) > len(headers):
            dropped += sum(1 for c in cells[len(headers) :] if c)
        padded = cells + [None] * (len(headers) - len(cells))
        rows.append(ParsedRow(row_number, dict(zip(headers, padded[: len(headers)]))))
    return rows, blank, dropped


def parse_csv(data: bytes, header_row: int = 1) -> ParseResult:
    text = _decode(data)
    try:
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel  # 單欄檔案 sniff 會失敗，預設逗號即可
    reader = list(csv.reader(io.StringIO(text), dialect))
    if len(reader) < header_row:
        raise ParserError(f"檔案不足 {header_row} 列，讀不到標題列")

    body_rows = reader[header_row:]
    headers = _normalize_headers(
        list(reader[header_row - 1]), _last_filled_column(body_rows)
    )
    body = ((header_row + 1 + i, list(r)) for i, r in enumerate(body_rows))
    rows, blank, dropped = _rows_from_matrix(headers, body)
    return ParseResult(headers, rows, blank, dropped)


def _decode(data: bytes) -> str:
    last_error: UnicodeDecodeError | None = None
    for encoding in CSV_ENCODINGS:
        try:
            return data.decode(encoding)
        except UnicodeDecodeError as exc:
            last_error = exc
    raise ParserError(
        f"無法判讀檔案編碼（試過 {', '.join(CSV_ENCODINGS)}）：{last_error}"
    )


def resolve_sheet(
    sheetnames: list[str], sheet_name: str | None, sheet_index: int | None
) -> str:
    """決定要讀哪一張工作表，回傳表名。

    名稱優先於索引：名稱是明確指定，索引是「位置上的第幾張」這種較鬆的說法，
    兩個都有值時當然聽明確的那個。兩個都沒有就維持原本行為取第一張。

    索引採 Python 負索引語意，所以 -1 = 最後一張。表名每期都不同的檔案
    （20261212-20261218 這種）寫死名字一定會壞，但位置固定。

    刻意只吃 sheetnames 而不是 workbook：這段是純粹的選擇邏輯，分開才能不開
    檔案直接測。
    """
    if sheet_name:
        if sheet_name not in sheetnames:
            raise ParserError(
                f"找不到工作表「{sheet_name}」，檔案裡有：{', '.join(sheetnames)}"
            )
        return sheet_name

    if sheet_index is not None:
        try:
            return sheetnames[sheet_index]
        except IndexError:
            raise ParserError(
                f"工作表索引 {sheet_index} 超出範圍，檔案只有 {len(sheetnames)} 張表："
                f"{', '.join(sheetnames)}"
            ) from None

    return sheetnames[0]


def parse_xlsx(
    data: bytes,
    sheet_name: str | None = None,
    header_row: int = 1,
    sheet_index: int | None = None,
) -> ParseResult:
    # data_only=True 取公式算出來的值；Eda 的檔常有公式欄，讀到公式字串會全錯。
    # xlsm 也走這條：openpyxl 讀巨集檔與一般 xlsx 同一條路，巨集內容不解析、
    # 不執行，我們也從不寫回檔案，所以不需要 keep_vba
    try:
        wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # openpyxl 的例外型別很雜，統一包成 ParserError
        raise ParserError(f"Excel 檔讀取失敗：{exc}") from exc

    try:
        resolved = resolve_sheet(wb.sheetnames, sheet_name, sheet_index)
        ws = wb[resolved]

        all_rows = list(ws.iter_rows(values_only=True))
        if len(all_rows) < header_row:
            raise ParserError(f"工作表不足 {header_row} 列，讀不到標題列")

        body_rows = all_rows[header_row:]
        headers = _normalize_headers(
            list(all_rows[header_row - 1]), _last_filled_column(body_rows)
        )
        body = ((header_row + 1 + i, list(r)) for i, r in enumerate(body_rows))
        rows, blank, dropped = _rows_from_matrix(headers, body)
        return ParseResult(headers, rows, blank, dropped, resolved)
    finally:
        wb.close()


# openpyxl 讀得了的 Excel 格式。xlsm 是帶巨集的 xlsx，結構相同
EXCEL_KINDS = ("xlsx", "xlsm")


def parse_file(
    data: bytes,
    file_kind: str,
    sheet_name: str | None,
    header_row: int,
    sheet_index: int | None = None,
) -> ParseResult:
    if file_kind == "csv":
        return parse_csv(data, header_row)
    if file_kind in EXCEL_KINDS:
        return parse_xlsx(data, sheet_name, header_row, sheet_index)
    raise ParserError(f"不支援的檔案類型：{file_kind}")
