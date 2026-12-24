"""原始資料匯入：上傳 → 預覽 → 確認。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.auth import DbSession, require_perm
from app.contracts import RowStatus
from app.periods import parse_period_from_sheet_name
from app.importing.service import (
    PREVIEW_DISPLAY_LIMIT,
    classify_for,
    ImportRejected,
    commit_import,
    discard_import,
    preview_import,
)
from app.models import (
    AuditLog,
    ImportBatch,
    ImportError as ImportErrorRow,
    RawRecord,
    SourceProfile,
    User,
)
from app.web import flash, render

router = APIRouter(prefix="/imports")

# 單檔上限；Eda 的日檔遠小於這個數，設限是為了擋住誤傳的大檔把記憶體吃光
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
MAX_ERRORS_SHOWN = 500


@router.get("")
async def list_imports(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("import.view"))]):
    batches = session.scalars(
        select(ImportBatch).order_by(ImportBatch.uploaded_at.desc()).limit(200)
    ).all()
    profiles = session.scalars(
        select(SourceProfile).where(SourceProfile.is_active).order_by(SourceProfile.name)
    ).all()
    return render(
        request,
        "imports/list.html",
        {"batches": batches, "profiles": profiles, "user": user},
    )


@router.post("")
async def upload(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("import.upload"))],
    profile_code: Annotated[str, Form()],
    file: Annotated[UploadFile, File()],
):
    data = await file.read()
    if not data:
        flash(request, "檔案是空的。", "error")
        return RedirectResponse("/imports", status_code=303)
    if len(data) > MAX_UPLOAD_BYTES:
        flash(request, f"檔案超過 {MAX_UPLOAD_BYTES // 1024 // 1024} MB 上限。", "error")
        return RedirectResponse("/imports", status_code=303)

    try:
        result = preview_import(
            session,
            data=data,
            filename=file.filename or "未命名檔案",
            profile_code=profile_code,
            actor=user.username,
            content_type=file.content_type,
        )
    except ImportRejected as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/imports", status_code=303)

    if result.blank_rows_skipped:
        flash(request, f"已跳過 {result.blank_rows_skipped} 列空白列。", "info")
    if result.cells_dropped:
        # 不擋下來，因為表格右側放註解的檔案是合理存在的；但一定要講出來，
        # 否則欄位就這樣無聲消失而解析還回報成功
        flash(
            request,
            f"有 {result.cells_dropped} 個儲存格因超出標題欄數被捨棄，"
            "標題列可能設錯——請到對照設定確認這個來源格式的「標題列號」。",
            "error",
        )
    return RedirectResponse(f"/imports/{result.batch.id}", status_code=303)


@router.get("/{batch_id}")
async def batch_detail(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("import.view"))], batch_id: int):
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        flash(request, f"找不到批次 #{batch_id}。", "error")
        return RedirectResponse("/imports", status_code=303)

    profile = session.get(SourceProfile, batch.profile_code)
    # 金額在 DB 是 micros 整數，顯示時要還原成人看得懂的金額
    money_fields = {m.target_field for m in profile.mappings if m.transform.startswith("money")}
    # (key, 顯示文字)：key 是 normalized 的鍵，維持英文 snake_case；
    # 只有表頭文字換成中文
    fields = [(m.target_field, m.display_name or m.target_field) for m in profile.mappings]

    records = session.scalars(
        select(RawRecord)
        .where(RawRecord.batch_id == batch_id)
        .order_by(RawRecord.source_row_number)
        .limit(PREVIEW_DISPLAY_LIMIT)
    ).all()
    errors = session.scalars(
        select(ImportErrorRow)
        .where(ImportErrorRow.batch_id == batch_id)
        .order_by(ImportErrorRow.row_number)
        .limit(MAX_ERRORS_SHOWN)
    ).all()

    # 表名與推算的期間對不上 —— 幾乎都是「複製上週的檔忘記改表名」或
    # 「下週才補匯上週的檔」，兩者都會把整期資料記到錯的期間
    from_name = parse_period_from_sheet_name(batch.sheet_name or "")
    period_mismatch = (
        from_name
        if from_name is not None
        and batch.period_start is not None
        and from_name != (batch.period_start, batch.period_end)
        else None
    )

    by_row: dict[int, object] = {}
    if batch.status == "committed":
        # 已匯入的批次不重算：重算是拿「現在的資料」比，結果會是「新增 0 列」，
        # 看起來像什麼都沒收進去。要顯示的是 commit 當下真正寫進去的計數。
        log = session.scalar(
            select(AuditLog)
            .where(AuditLog.action == "import.commit", AuditLog.object_id == str(batch.id))
            .order_by(AuditLog.at.desc())
        )
        counts = dict((log.detail or {}).get("rows") or {}) if log else {}
    else:
        # 狀態涵蓋這批全部的列，不只畫面上畫出來的那幾列 —— 否則「已收過 N 列」
        # 這個數字是錯的，而且錯得安靜
        all_records = session.scalars(
            select(RawRecord)
            .where(RawRecord.batch_id == batch_id)
            .order_by(RawRecord.source_row_number)
        ).all()
        decisions = classify_for(
            session,
            profile,
            [{"source_row_number": r.source_row_number, "normalized": r.normalized}
             for r in all_records],
            batch.period_start,
        )
        by_row = {d.row_number: d for d in decisions}
        counts = {status.value: 0 for status in RowStatus}
        for d in decisions:
            counts[d.status.value] += 1

    return render(
        request,
        "imports/detail.html",
        {
            "batch": batch,
            "profile": profile,
            "fields": fields,
            "money_fields": money_fields,
            "records": records,
            "decisions": by_row,
            "period_mismatch": period_mismatch,
            "counts": counts,
            # 衝突列的勾選框只畫在顯示得出來的那幾列上；超出上限的勾不到，
            # 不講出來操作者會以為自己已經處理完了
            "conflicts_shown": sum(
                1 for rec in records
                if (d := by_row.get(rec.source_row_number)) is not None
                and d.status is RowStatus.CONFLICT
            ),
            "errors": errors,
            "errors_truncated": batch.error_rows > len(errors),
            "preview_limit": PREVIEW_DISPLAY_LIMIT,
            "user": user,
        },
    )


@router.post("/{batch_id}/commit")
async def commit(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("import.commit"))],
    batch_id: int,
    accept_errors: Annotated[str | None, Form()] = None,
    overwrite: Annotated[list[str], Form()] = [],
):
    # 勾選框的值是用 @ 接起來的身分：合約是「帳號@進場日」，期間發放多一段
    # 期間起日。寫死兩段的話，週表的勾選永遠比不中，而且那個二元組剛好是
    # 合約鍵 —— 會變成改到合約而不是這一期的發放。
    overwrite_keys = {
        tuple(parts)
        for item in overwrite
        if len(parts := item.split("@")) in (2, 3) and all(parts)
    }
    try:
        batch = commit_import(
            session,
            batch_id,
            actor=user.username,
            accept_errors=accept_errors is not None,
            overwrite_keys=overwrite_keys,
        )
    except ImportRejected as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)

    # 刻意不在這裡報列數：ok_rows 含「解析成功但缺合約鍵、其實沒寫進去」的列，
    # 報出來就是說謊。分項摘要在下面的預覽頁上，這裡只確認動作完成
    flash(request, f"批次 #{batch.id} 已匯入，詳情見下方摘要。", "success")
    return RedirectResponse(f"/imports/{batch.id}", status_code=303)


@router.post("/{batch_id}/discard")
async def discard(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("import.discard"))], batch_id: int):
    try:
        discard_import(session, batch_id, actor=user.username)
    except ImportRejected as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)

    flash(request, f"批次 #{batch_id} 已丟棄。", "info")
    return RedirectResponse("/imports", status_code=303)
