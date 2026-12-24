"""兩段式匯入：上傳解析成 parsed 批次，使用者確認後才 committed。

為什麼分兩段：匯入是會進到報表與出入金的資料，使用者要先看到「這批有幾列
成功、哪幾列失敗」再決定收不收，不能上傳即生效。parsed 批次隨時可丟棄，
而且不佔用「同檔案只能匯入一次」的名額（那道 unique index 只管 committed）。

寫入一律走 insert().values() 批次，不用 ORM 逐筆 add：在 Turso 上每個
statement 是一次網路往返（實測 92 ms），五千列逐筆要跑 460 秒；合併成
多列 VALUES 之後是 1.9 秒。SQLAlchemy 的 insertmanyvalues 幫不上忙 ——
它只在需要 RETURNING 時才合併，bulk insert 仍退化成逐筆。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import date
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from app.audit import record_action
from app.errors import is_unique_violation
from app.importing.mapper import (
    MappingRule,
    build_snapshot,
    map_row,
    missing_columns,
    rules_from_snapshot,
    validate_pairs,
)
from app.importing.parser import ParserError, parse_file
from app.importing.writing import (
    INSERT_CHUNK,
    bulk_insert,
    classify_for,
    write_records,
)
from app.models import (
    ImportBatch,
    ImportError as ImportErrorRow,
    ImportFile,
    RawRecord,
    SourceProfile,
    utcnow,
)
from app.periods import parse_period_from_sheet_name, week_period

# 畫面最多畫幾列。原本是 20，但 Eda 的總表就有 24 列，看不完等於沒看到。
# 名稱與數值來自 2026-12-21-匯入預覽篩選 spec §2.6；同節的 FILTER_SCAN_LIMIT
# 屬於篩選層，等那部分實作時再加。
PREVIEW_DISPLAY_LIMIT = 500

# 每個 INSERT statement 塞幾列。500 列 × 5 欄 = 2500 個綁定參數，離 SQLite 的
# 上限還很遠，而且五千列只要十次往返。
INSERT_CHUNK = 500


class ImportRejected(Exception):
    """整批不能收。訊息直接顯示給使用者。"""


class DuplicateImport(ImportRejected):
    """同一個檔案、同一個來源格式已經匯入過了。"""

    def __init__(self, existing: ImportBatch) -> None:
        super().__init__(
            f"這個檔案已經用「{existing.profile_code}」在批次 #{existing.id}"
            f"（{existing.filename}）匯入過了，時間 "
            f"{existing.committed_at:%Y-%m-%d %H:%M}，內容雜湊相同。"
        )
        self.existing = existing


@dataclass
class PreviewResult:
    batch: ImportBatch
    blank_rows_skipped: int
    # > 0 代表有非空儲存格因超出標題欄數被捨棄，幾乎都是 header_row 設錯
    cells_dropped: int = 0
    decisions: list[RowDecision] = field(default_factory=list)
    # 表名解析得出來、但與推算的期間不一致時放這裡（警告用，不擋）
    period_mismatch: tuple[date, date] | None = None


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _rules_for(profile: SourceProfile) -> list[MappingRule]:
    if not profile.mappings:
        raise ImportRejected(
            f"來源格式「{profile.name}」還沒有欄位對照設定，請先到對照設定頁新增。"
        )
    return [
        MappingRule(m.source_column, m.target_field, m.transform, m.required)
        for m in profile.mappings
    ]


def find_committed_duplicate(
    session: Session, file_sha256: str, profile_code: str
) -> ImportBatch | None:
    """同一個檔案配同一個來源格式才算重複。

    一個 xlsm 裡有總表與週表兩張工作表，各自是一個 profile、各自是一批不同
    的資料 —— 只比 sha256 會把第二張表誤判成重複檔案擋掉。
    """
    return session.scalar(
        select(ImportBatch).where(
            ImportBatch.file_sha256 == file_sha256,
            ImportBatch.profile_code == profile_code,
            ImportBatch.status == "committed",
        )
    )


@dataclass
class StagedUpload:
    batch: ImportBatch
    # 檔案實際的欄位，對照畫面的左欄
    columns: list[str]
    # 表名解析得出來、但與推算的期間不一致（警告用，不擋）
    period_mismatch: tuple[date, date] | None = None


def begin_import(
    session: Session,
    *,
    data: bytes,
    filename: str,
    profile_code: str,
    actor: str,
    content_type: str | None = None,
) -> StagedUpload:
    """收下檔案，建一個等待欄位對照的批次。不解析任何資料列。

    期間在這裡就凍結：週五上傳、隔天才做對照與確認時，這批資料仍然屬於
    上傳當下那一週（spec §3）。
    """
    profile = session.get(SourceProfile, profile_code)
    if profile is None:
        raise ImportRejected(f"找不到來源格式「{profile_code}」。")
    if not profile.mappings:
        raise ImportRejected(
            f"來源格式「{profile.name}」還沒有欄位對照設定，請先到對照設定頁新增。"
        )

    file_sha256 = sha256_of(data)
    if existing := find_committed_duplicate(session, file_sha256, profile_code):
        raise DuplicateImport(existing)

    try:
        parsed = parse_file(
            data, profile.file_kind, profile.sheet_name, profile.header_row,
            profile.sheet_index,
        )
    except ParserError as exc:
        raise ImportRejected(str(exc)) from exc

    period: tuple[date, date] | None = None
    period_mismatch: tuple[date, date] | None = None
    if profile.record_kind == "bonus_period":
        period = week_period(utcnow())
        # 表名只拿來比對示警：它是人取的、會忘記改，讀不出來不是錯誤
        from_name = parse_period_from_sheet_name(parsed.sheet_name or "")
        if from_name is not None and from_name != period:
            period_mismatch = from_name

    batch = ImportBatch(
        filename=filename,
        file_sha256=file_sha256,
        file_size=len(data),
        profile_code=profile_code,
        status="awaiting_mapping",
        uploaded_by=actor,
        total_rows=len(parsed.rows),
        period_start=period[0] if period else None,
        period_end=period[1] if period else None,
        sheet_name=parsed.sheet_name,
    )
    session.add(batch)
    session.flush()

    # 同一份內容只存一次 —— 一個檔案的兩張工作表是兩個批次，內容是同一份
    if session.get(ImportFile, file_sha256) is None:
        session.add(
            ImportFile(sha256=file_sha256, content=data, content_type=content_type)
        )
    session.commit()

    return StagedUpload(
        batch=batch, columns=list(parsed.columns), period_mismatch=period_mismatch
    )


def preview_import(
    session: Session,
    *,
    data: bytes,
    filename: str,
    profile_code: str,
    actor: str,
    content_type: str | None = None,
) -> PreviewResult:
    """解析上傳的檔案，建立 parsed 批次。不會寫進正式資料。"""
    profile = session.get(SourceProfile, profile_code)
    if profile is None:
        raise ImportRejected(f"找不到來源格式「{profile_code}」。")
    rules = _rules_for(profile)

    file_sha256 = sha256_of(data)
    if existing := find_committed_duplicate(session, file_sha256, profile_code):
        raise DuplicateImport(existing)

    try:
        parsed = parse_file(
            data,
            profile.file_kind,
            profile.sheet_name,
            profile.header_row,
            profile.sheet_index,
        )
    except ParserError as exc:
        raise ImportRejected(str(exc)) from exc

    if missing := missing_columns(rules, parsed.columns):
        raise ImportRejected(
            "檔案缺少對照設定需要的欄位："
            + "、".join(missing)
            + "。檔案實際欄位："
            + "、".join(parsed.columns)
            + "。若 Eda 改了格式，請到對照設定頁調整。"
        )

    period: tuple[date, date] | None = None
    period_mismatch: tuple[date, date] | None = None
    if profile.record_kind == "bonus_period":
        period = week_period(utcnow())
        # 表名只拿來比對示警：它是人取的、會忘記改，讀不出來不是錯誤
        from_name = parse_period_from_sheet_name(parsed.sheet_name or "")
        if from_name is not None and from_name != period:
            period_mismatch = from_name

    batch = ImportBatch(
        filename=filename,
        file_sha256=file_sha256,
        file_size=len(data),
        profile_code=profile_code,
        status="parsed",
        uploaded_by=actor,
        total_rows=len(parsed.rows),
        period_start=period[0] if period else None,
        period_end=period[1] if period else None,
        sheet_name=parsed.sheet_name,
    )
    session.add(batch)
    session.flush()  # 取得 batch.id

    # 原始檔跟著 DB 走，換機器也回溯得到來源。同一份內容只存一次 ——
    # 一個檔案的兩張工作表是兩個批次，但內容是同一份。
    if session.get(ImportFile, file_sha256) is None:
        session.add(
            ImportFile(sha256=file_sha256, content=data, content_type=content_type)
        )

    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for row in parsed.rows:
        mapped = map_row(row.row_number, row.values, rules)
        if mapped.ok:
            records.append(
                {
                    "batch_id": batch.id,
                    "source_row_number": row.row_number,
                    "normalized": mapped.normalized,
                    "raw": row.values,
                }
            )
        else:
            errors.extend(
                {
                    "batch_id": batch.id,
                    "row_number": row.row_number,
                    "column_name": err.column,
                    "reason": err.reason,
                    "raw_text": str(row.values.get(err.column)),
                }
                for err in mapped.errors
            )

    bulk_insert(session, RawRecord, records)
    bulk_insert(session, ImportErrorRow, errors)

    batch.ok_rows = len(records)
    batch.error_rows = len(parsed.rows) - len(records)
    session.commit()

    decisions = classify_for(session, profile, records, period[0] if period else None)
    return PreviewResult(
        batch=batch,
        blank_rows_skipped=parsed.blank_rows_skipped,
        cells_dropped=parsed.cells_dropped,
        decisions=decisions,
        period_mismatch=period_mismatch,
    )


def default_pairs(
    session: Session, profile: SourceProfile, columns: Sequence[str]
) -> tuple[dict[str, str | None], str]:
    """對照畫面的預設選擇，以及它是從哪來的。

    先找這個 profile 上一批 committed 的快照：Eda 永久改格式時，修一次之後
    下次的預設值就是對的，而 profile 一行都不會被寫。沒有歷史才退回 profile。

    內部欄位的清單一律來自 profile.mappings，不是快照 —— profile 新增欄位
    之後，對照畫面要看得到那個新欄位。
    """
    present = set(columns)
    remembered: dict[str, str | None] = {}
    source = "profile"

    last = session.scalar(
        select(ImportBatch)
        .where(
            ImportBatch.profile_code == profile.code,
            ImportBatch.status == "committed",
            ImportBatch.mapping_snapshot.is_not(None),
        )
        .order_by(ImportBatch.committed_at.desc())
        .limit(1)
    )
    if last is not None:
        remembered = {
            row["target_field"]: row.get("source_column")
            for row in last.mapping_snapshot or []
        }
        source = "last_batch"

    pairs: dict[str, str | None] = {}
    for m in profile.mappings:
        candidate = remembered.get(m.target_field, m.source_column)
        # 記得的欄名這次不存在就留空，不要讓畫面指向一個不在檔案裡的欄位
        pairs[m.target_field] = candidate if candidate in present else None

    return pairs, source


def apply_mapping(
    session: Session,
    batch_id: int,
    *,
    pairs: dict[str, str | None],
    actor: str,
) -> PreviewResult:
    """確認欄位對照，據此解析全部資料列。

    pairs 的方向是「內部欄位 → 來源欄名」，與畫面的視覺方向相反：transform
    掛在內部欄位上，而「一個內部欄位只能有一個來源」是真的約束，反過來不是。
    用 dict 表達就天然擋掉同一個內部欄位對兩次。

    可以重做 —— 對照選錯時的出路不該是「丟棄整批重傳」，檔案已經在
    ImportFile 裡了。已匯入的批次當然不行。
    """
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise ImportRejected(f"找不到批次 #{batch_id}。")
    if batch.status == "committed":
        raise ImportRejected(
            f"批次 #{batch_id} 已經匯入過了，不能重做對照 —— 請重新上傳這個檔案。"
        )

    profile = session.get(SourceProfile, batch.profile_code)
    if profile is None:
        raise ImportRejected(f"找不到來源格式「{batch.profile_code}」。")
    if not profile.mappings:
        raise ImportRejected(
            f"來源格式「{profile.name}」的欄位對照設定已經被清空，無法決定這批怎麼讀。"
        )

    stored = session.get(ImportFile, batch.file_sha256)
    if stored is None:
        raise ImportRejected(
            f"批次 #{batch_id} 的原始檔已經不在系統裡，請重新上傳這個檔案。"
        )

    try:
        parsed = parse_file(
            stored.content, profile.file_kind, profile.sheet_name, profile.header_row,
            profile.sheet_index,
        )
    except ParserError as exc:
        raise ImportRejected(str(exc)) from exc

    # profile 可能在上傳之後被改過，所以拿當下的 mappings 重新驗證
    known = {m.target_field for m in profile.mappings}
    pairs = {k: v for k, v in pairs.items() if k in known}
    if problems := validate_pairs(profile.mappings, pairs, parsed.columns):
        raise ImportRejected("　".join(problems))

    # 重做對照：舊的解析結果整個換掉，不是疊上去
    session.execute(delete(ImportErrorRow).where(ImportErrorRow.batch_id == batch_id))
    session.execute(delete(RawRecord).where(RawRecord.batch_id == batch_id))

    snapshot = build_snapshot(profile.mappings, pairs)
    rules = rules_from_snapshot(snapshot)

    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for row in parsed.rows:
        mapped = map_row(row.row_number, row.values, rules)
        if mapped.ok:
            records.append(
                {
                    "batch_id": batch.id,
                    "source_row_number": row.row_number,
                    "normalized": mapped.normalized,
                    "raw": row.values,
                }
            )
        else:
            errors.extend(
                {
                    "batch_id": batch.id,
                    "row_number": row.row_number,
                    "column_name": err.column,
                    "reason": err.reason,
                    "raw_text": str(row.values.get(err.column)),
                }
                for err in mapped.errors
            )

    bulk_insert(session, RawRecord, records)
    bulk_insert(session, ImportErrorRow, errors)

    batch.mapping_snapshot = snapshot
    batch.status = "parsed"
    batch.total_rows = len(parsed.rows)
    batch.ok_rows = len(records)
    batch.error_rows = len(parsed.rows) - len(records)

    record_action(
        session,
        actor=actor,
        action="import.mapping",
        object_type="import_batch",
        object_id=str(batch.id),
        detail={"pairs": pairs, "columns": list(parsed.columns)},
    )
    session.commit()

    decisions = classify_for(session, profile, records, batch.period_start)
    return PreviewResult(
        batch=batch,
        blank_rows_skipped=parsed.blank_rows_skipped,
        cells_dropped=parsed.cells_dropped,
        decisions=decisions,
    )


def commit_import(
    session: Session,
    batch_id: int,
    *,
    actor: str,
    accept_errors: bool,
    overwrite_keys: set[tuple[str, str]] | None = None,
) -> ImportBatch:
    """把 parsed 批次收進正式資料。"""
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise ImportRejected(f"找不到批次 #{batch_id}。")
    if batch.status == "committed":
        raise ImportRejected(f"批次 #{batch_id} 已經匯入過了。")
    if batch.status != "parsed":
        raise ImportRejected(f"批次 #{batch_id} 狀態是 {batch.status}，不能匯入。")

    # 權責分離：一個人從頭到尾把錯的數字推進正式資料，這是唯一的閘門。
    # 系統管理也擋 —— 擋的是流程不是信任。丟棄（discard_import）不擋，
    # 那只是丟掉還沒入帳的解析結果，沒有重複入帳的風險
    if batch.uploaded_by == actor:
        raise ImportRejected(
            f"批次 #{batch_id} 是你自己上傳的，要由另一個人確認匯入。"
            "系統上目前只有你一個人的話，先到「帳號管理」開一個有「確認匯入」"
            "權限的帳號（審核主管或系統管理）。"
        )

    # 有錯誤列時要操作者明確表態，避免「成功匯入」四個字蓋掉沒進來的資料
    if batch.error_rows and not accept_errors:
        raise ImportRejected(
            f"這批有 {batch.error_rows} 列解析失敗。要只收成功的 {batch.ok_rows} 列，"
            "請勾選確認；否則請修正原檔後重新上傳。"
        )
    if batch.ok_rows == 0:
        raise ImportRejected("這批沒有任何一列解析成功，無法匯入。")

    # 驗證都在改狀態之前做完：先改 status 等於先占住 partial unique index 的
    # 名額，而且失敗時留下「狀態已匯入但正式資料沒寫」的批次
    profile = session.get(SourceProfile, batch.profile_code)
    if profile is None:
        raise ImportRejected(
            f"找不到來源格式「{batch.profile_code}」—— 它可能已經被刪掉了。"
        )
    if profile.record_kind not in ("contract", "bonus_period"):
        raise ImportRejected(
            f"來源格式「{profile.code}」沒有設定「每列是什麼」（record_kind）。"
            "請到對照設定頁補上，否則這批資料不知道該寫進合約還是期間發放。"
        )
    if profile.record_kind == "bonus_period" and batch.period_start is None:
        raise ImportRejected(
            f"批次 #{batch.id} 沒有期間 —— 它是在系統支援期間之前上傳的。"
            "請重新上傳這個檔案，期間會以上傳當下的那一週計算。"
        )

    batch.status = "committed"
    batch.committed_at = utcnow()
    batch.committed_by = actor
    try:
        session.flush()
    except Exception as exc:
        # 兩個分頁同時送出同一個檔時，unique index 會擋掉後到的那個。
        # 例外型別兩種後端不一樣，判斷交給 errors.is_unique_violation。
        session.rollback()
        if not is_unique_violation(exc):
            raise
        existing = find_committed_duplicate(
            session, batch.file_sha256, batch.profile_code
        )
        if existing is not None:
            raise DuplicateImport(existing) from exc
        raise

    counts = write_records(
        session, batch, profile, actor=actor, overwrite_keys=overwrite_keys or set()
    )

    record_action(
        session,
        actor=actor,
        action="import.commit",
        object_type="import_batch",
        object_id=str(batch.id),
        detail={
            "filename": batch.filename,
            "sha256": batch.file_sha256,
            "ok_rows": batch.ok_rows,
            "error_rows": batch.error_rows,
            "accepted_errors": accept_errors,
            "rows": counts,
        },
    )
    session.commit()
    return batch


def discard_import(session: Session, batch_id: int, *, actor: str) -> None:
    """丟棄還沒確認的批次。已匯入的不能用這個刪。

    整個 batch 刪掉 —— 原始列、錯誤列、存起來的原始檔都靠 relationship 的
    cascade 一起走，丟棄也就不會佔住「同檔案同格式只能匯入一次」的名額
    （那道 partial unique index 只認 committed）。
    """
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        raise ImportRejected(f"找不到批次 #{batch_id}。")
    if batch.status == "committed":
        raise ImportRejected(
            f"批次 #{batch_id} 已匯入，不能直接丟棄 —— 已匯入的資料可能已經進了報表。"
        )

    # 原始檔是共用的：別的批次還指著同一份內容時不能刪
    sha = batch.file_sha256
    still_needed = session.scalar(
        select(func.count(ImportBatch.id)).where(
            ImportBatch.file_sha256 == sha, ImportBatch.id != batch_id
        )
    )
    if not still_needed:
        stored = session.get(ImportFile, sha)
        if stored is not None:
            session.delete(stored)

    record_action(
        session,
        actor=actor,
        action="import.discard",
        object_type="import_batch",
        object_id=str(batch_id),
        detail={
            "filename": batch.filename,
            "sha256": batch.file_sha256,
            "total_rows": batch.total_rows,
        },
    )
    session.delete(batch)
    session.commit()
