"""匯出紀錄：編號、登記、人工確認上傳。

跟 app/importing/service.py 對稱 —— 匯入有 import_batch，匯出有 export_record。
不自己 commit，呼叫端把「產檔」和「登記」放在同一個交易裡。

這裡還沒有防重。防重要的是「每一列綁定來源資料、已進過批次的不可再進新批次」
（需求第 6 節第 2 點），那需要 crm_movement 那張表。現在 confirm() 只是一個
人工註記：它記下誰在什麼時候說「這份上傳過了」，但攔不住任何人再匯出一次。
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import record_action
from app.config import get_settings
from app.errors import is_unique_violation
from app.importing.writing import bulk_insert
from app.models import ExportLine, ExportRecord

CRM = "crm"
DATA = "data"

# export_line.source_kind
# PERIOD 是 bonus_period（Eda 的週表工作表匯進來的）那條線，2026-12-30 停用；
# 常數留著是因為舊的 export_line 列裡存著這個字串
PERIOD = "period"
CONTRACT = "contract"
# 某一張合約在某一期的發放（系統從總表即時算出來的）。source_id 放的是
# 合約 id，發放日另外存在 payout_date —— 同一張合約每個月都發一次，少了日期
# 就分不出是哪一次。與 PERIOD、CONTRACT 的 id 各自獨立，混用會把別人的匯出
# 紀錄算到自己頭上
WEEKLY = "weekly"

GENERATED = "generated"
CONFIRMED = "confirmed"
# 作廢：這份檔不算數了，它帶走的列回到「尚未匯出」可以重出。
# 只有 generated 能作廢 —— confirmed 代表 CRM 那邊已經真的入帳了
VOIDED = "voided"

class AlreadyConfirmed(Exception):
    """這份已經確認過了。重複確認會蓋掉原本的操作者與時間。"""


class CodeTaken(Exception):
    """編號被搶走了（兩個人同一秒按下匯出）。重試一次就會拿到下一個號。"""


def _stamp() -> datetime:
    """檔名裡的時間用當地時區。

    DB 一律存 UTC，但檔名是拿去跟人對帳的東西 —— 檔名寫 09:45 而操作者記得
    自己是下午五點按的，對帳時第一個反應是「這不是我那份」。
    """
    return datetime.now(ZoneInfo(get_settings().display_timezone))


def _next_code(session: Session, today: date) -> str:
    """EX-20261223-001。日期與序號都在編號裡，檔名直接用它。"""
    prefix = f"EX-{today:%Y%m%d}-"
    # 用 MAX 而不是 COUNT：有人刪掉當天中間那一筆的話，COUNT 會算出一個已經
    # 用掉的號，撞號之後重試還是同一個號 —— 當天就再也匯不出東西。
    # 序號補到三位，所以字串比大小等同數字比大小。
    last = session.scalar(
        select(func.max(ExportRecord.code)).where(ExportRecord.code.startswith(prefix))
    )
    nth = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{nth:03d}"


def record_export(
    session: Session,
    *,
    actor: str,
    kind: str,
    source: str,
    file_format: str,
    content: bytes,
    row_count: int,
    amount_field: str | None = None,
    total_micros: int | None = None,
    filters: dict[str, str] | None = None,
    today: date | None = None,
) -> ExportRecord:
    """登記一次匯出。回傳的 record.code 要當檔名用。

    內容雜湊存的是真正送出去那串 bytes —— 日後有人拿著一個檔來問「這是哪一次
    匯出的」，比對得出來才有意義。
    """
    # 日期、時分秒、序號三者同源於當地時間。混用 date.today()（機器時區，
    # server 上是 UTC）會在跨午夜時產生「日期是昨天、時間是今天」的檔名，
    # 而且當日序號會跟日期對不起來 —— 兩個檔名撞在一起才會發現。
    stamp = _stamp()
    today = today or stamp.date()
    digest = hashlib.sha256(content).hexdigest()
    code = _next_code(session, today)
    # 帶到秒的 timestamp 加當日序號：同一秒按兩次也不會是同一個檔名，
    # 而週表的每一列就是靠這個字串指回自己被送出去的那一份
    # 前綴要讓拿到檔的人第一眼知道這能不能上傳 CRM。只有 CSV 能上傳，
    # 同樣七欄的 xlsx 是給人核對用的，叫 crm- 會害人拿去上傳
    if kind != CRM:
        prefix = source
    else:
        prefix = "crm" if file_format == "csv" else "crm-review"
    file_name = (
        f"{prefix}-{today:%Y%m%d}-{stamp:%H%M%S}-{code.rsplit('-', 1)[1]}.{file_format}"
    )

    record = ExportRecord(
        code=code,
        file_name=file_name,
        kind=kind,
        source=source,
        file_format=file_format,
        amount_field=amount_field,
        row_count=row_count,
        total_micros=total_micros,
        content_sha256=digest,
        filters=filters or {},
        status=GENERATED,
        created_by=actor,
    )
    session.add(record)
    try:
        session.flush()
    except Exception as exc:        # noqa: BLE001 — 下一行才判斷是不是撞號
        # 刻意不在這裡 rollback 再重試：session 是呼叫端的，在這裡 rollback
        # 會把它還沒 commit 的其他工作一起抹掉。撞號只可能發生在兩個人同一秒
        # 按下匯出，讓呼叫端決定怎麼處理比較誠實。
        if is_unique_violation(exc):
            raise CodeTaken("匯出編號剛好被另一個人取走了，請再按一次。") from exc
        raise

    record_action(
        session,
        actor=actor,
        action="export.create",
        object_type="export_record",
        object_id=record.code,
        detail={
            "kind": kind, "source": source, "format": file_format,
            "amount_field": amount_field, "rows": row_count,
            "total_micros": total_micros, "sha256": digest,
            "file_name": file_name, "filters": filters or {},
        },
    )
    return record


def confirm_uploaded(session: Session, record: ExportRecord, *, actor: str) -> None:
    """人工確認這份已經上傳到 CRM，記下操作者與時間（需求第 6 節第 3 點）。"""
    if record.status == CONFIRMED:
        raise AlreadyConfirmed(
            f"{record.code} 已經由 {record.confirmed_by} 確認過了，不會重複記。"
        )

    record.status = CONFIRMED
    record.confirmed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    record.confirmed_by = actor
    record_action(
        session,
        actor=actor,
        action="export.confirm_uploaded",
        object_type="export_record",
        object_id=record.code,
        detail={"rows": record.row_count, "total_micros": record.total_micros},
    )


class CannotVoid(Exception):
    """這份匯出不能作廢。訊息直接顯示給操作者。"""


def void(session: Session, record: ExportRecord, *, actor: str, reason: str) -> None:
    """作廢這份匯出：它帶走的列回到「尚未匯出」，可以重新匯出。

    confirmed 一律擋下。CRM 的批次上傳沒有任何防重機制，那邊已經真的入帳了，
    作廢重出就是第二次入帳，而我們擋不住 —— CRM 不知道我們作廢了什麼。
    要更正只能產生方向相反的沖銷列，走新的批次上傳。
    （2026-12-24 Robert 拍板）

    export_line 不刪：那是「這次匯出帶走了哪些列」的歷史，作廢的是匯出這件事
    不是歷史本身。查詢端靠 status 排除就夠了。
    """
    reason = reason.strip()
    if not reason:
        raise CannotVoid("請寫下作廢原因 —— 事後要回答「為什麼作廢」只剩這裡。")
    if record.status == CONFIRMED:
        raise CannotVoid(
            f"{record.code} 已經確認上傳 CRM，不能作廢。CRM 那邊已經入帳，"
            "作廢重出會變成第二次入帳。要更正請產生方向相反的沖銷列，走新的批次。"
        )
    if record.status == VOIDED:
        raise CannotVoid(f"{record.code} 已經由 {record.voided_by} 作廢過了。")

    record.status = VOIDED
    record.voided_at = datetime.now(timezone.utc).replace(tzinfo=None)
    record.voided_by = actor
    record.void_reason = reason
    record_action(
        session,
        actor=actor,
        action="export.voided",
        object_type="export_record",
        object_id=record.code,
        detail={"rows": record.row_count, "reason": reason},
    )


def record_lines(
    session: Session,
    *,
    export_code: str,
    source_kind: str,
    source_ids: list[int],
    amount_field: str | None = None,
    payout_date: date | None = None,
) -> None:
    """把這次匯出帶走的每一列記下來。

    「這筆出過沒」要針對 (來源列, 發放日, 金額欄) 問 —— 同一期的小計與 MT 扣帳
    是兩筆不同的錢，各自獨立；而週表那條線的來源列是合約，同一張合約每個月
    發一次，不帶發放日就分不出是哪一次。

    走批次 insert：Turso 上每個 statement 是一次網路往返（見 README）。
    """
    if not source_ids:
        return
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    bulk_insert(
        session,
        ExportLine,
        [
            {
                "export_code": export_code,
                "source_kind": source_kind,
                "source_id": source_id,
                "amount_field": amount_field,
                "payout_date": payout_date,
                "created_at": now,
            }
            for source_id in source_ids
        ],
    )


def exported_lookup(
    session: Session,
    *,
    source_kind: str,
    source_ids: list[int],
    amount_field: str | None = None,
    payout_date: date | None = None,
) -> dict[int, tuple[str, str]]:
    """這些列在這個金額欄上出過哪一次匯出：{來源列 id: (編號, 檔名)}。

    同一列出過好幾次就取最近的那一次（依 id 遞增覆蓋）—— 畫面只放得下一個，
    而最近一次才是操作者接下來要對帳的那一份。
    """
    if not source_ids:
        return {}
    stmt = (
        select(ExportLine.source_id, ExportLine.export_code, ExportRecord.file_name)
        .join(ExportRecord, ExportRecord.code == ExportLine.export_code)
        .where(
            ExportLine.source_kind == source_kind,
            ExportLine.source_id.in_(source_ids),
            ExportRecord.status != VOIDED,
            ExportLine.amount_field.is_(None)
            if amount_field is None
            else ExportLine.amount_field == amount_field,
            ExportLine.payout_date.is_(None)
            if payout_date is None
            else ExportLine.payout_date == payout_date,
        )
        .order_by(ExportLine.id)
    )
    return {row[0]: (row[1], row[2]) for row in session.execute(stmt)}


def exported_weekly(
    session: Session,
    *,
    source_ids: list[int],
    amount_field: str | None = None,
) -> dict[tuple[int, date], tuple[str, str]]:
    """週表那條線的「出過沒」：{(合約 id, 發放日): (編號, 檔名)}。

    發放現算、沒有自己的主鍵，所以鍵是 (合約, 發放日) 這一對 —— 只用合約的話，
    同一張合約第一期出過之後，往後每一期都會被當成已匯出（見 ExportLine）。

    一次問完整頁的列，不是一列問一次：Turso 上每個 statement 是一次網路往返。
    """
    if not source_ids:
        return {}
    stmt = (
        select(ExportLine.source_id, ExportLine.payout_date,
               ExportLine.export_code, ExportRecord.file_name)
        .join(ExportRecord, ExportRecord.code == ExportLine.export_code)
        .where(
            ExportLine.source_kind == WEEKLY,
            ExportLine.source_id.in_(source_ids),
            ExportLine.payout_date.is_not(None),
            ExportRecord.status != VOIDED,
            ExportLine.amount_field.is_(None)
            if amount_field is None
            else ExportLine.amount_field == amount_field,
        )
        .order_by(ExportLine.id)
    )
    return {(row[0], row[1]): (row[2], row[3]) for row in session.execute(stmt)}


def exported_ids(*, source_kind: str, amount_field: str | None = None,
                 payout_date: date | None = None):
    """子查詢：這個金額欄已經出過的來源列 id。給列表頁的「尚未匯出」篩選用。

    一定要 join export_record 把作廢的排除掉 —— 漏了這個，作廢之後「只匯
    沒出過的」還是會把那些列濾掉，等於作廢了卻重出不了。
    """
    return (
        select(ExportLine.source_id)
        .join(ExportRecord, ExportRecord.code == ExportLine.export_code)
        .where(
            ExportLine.source_kind == source_kind,
            ExportRecord.status != VOIDED,
            ExportLine.amount_field.is_(None)
            if amount_field is None
            else ExportLine.amount_field == amount_field,
            ExportLine.payout_date.is_(None)
            if payout_date is None
            else ExportLine.payout_date == payout_date,
        )
    )
