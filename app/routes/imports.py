"""原始資料匯入：上傳 → 預覽 → 確認。"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app.auth import DbSession, require_perm
from app.contracts import IDENTITY_FIELDS, RowStatus
from app.importing.mapper import SPLIT_FIELD_LABELS, SPLIT_TRANSFORMS
from app.importing.parser import ParserError, parse_file
from app.periods import parse_period_from_sheet_name
from app.importing.service import (
    PREVIEW_DISPLAY_LIMIT,
    apply_mapping,
    begin_import,
    classify_for,
    default_pairs,
    discard_import,
    void_import,
    DuplicateImport,
    ImportRejected,
    commit_import,
)
from app.models import (
    AuditLog,
    ImportBatch,
    ImportError as ImportErrorRow,
    ImportFile,
    RawRecord,
    SourceProfile,
    User,
)
from app.web import flash, fmt_dt, render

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
        staged = begin_import(
            session,
            data=data,
            filename=file.filename or "未命名檔案",
            profile_code=profile_code,
            actor=user.username,
            content_type=file.content_type,
        )
    except DuplicateImport as exc:
        # 重傳同一份檔是「不用做」而不是「做錯了」。防線不動（不建批次），
        # 只是別用紅字 —— 每週拿到的檔本來就可能跟上週是同一份
        prior = exc.existing
        flash(
            request,
            f"這個檔已經用「{prior.profile_code}」匯入過了"
            f"（批次 #{prior.id}，{fmt_dt(prior.committed_at, '%m-%d %H:%M')}），已略過。",
        )
        return RedirectResponse("/imports", status_code=303)
    except ImportRejected as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/imports", status_code=303)

    if staged.period_mismatch is not None:
        start, end = staged.period_mismatch
        flash(
            request,
            f"工作表名稱寫的期間是 {start}～{end}，與上傳當下推算的這一期不同。"
            "確認一下是不是拿到上一期的檔。",
            "error",
        )
    return RedirectResponse(f"/imports/{staged.batch.id}/mapping", status_code=303)


@router.get("/{batch_id}/mapping")
async def mapping_form(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("import.upload"))],
    batch_id: int,
):
    """欄位對照：每次匯入都要經過，即使欄名全部對得上。

    停留是故意的 —— Eda 隨時可能改欄位，而匯進來的是要發錢的資料。
    """
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        flash(request, f"找不到批次 #{batch_id}。", "error")
        return RedirectResponse("/imports", status_code=303)
    if batch.status == "committed":
        flash(request, f"批次 #{batch_id} 已匯入，不能重做對照。", "error")
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)

    profile = session.get(SourceProfile, batch.profile_code)
    stored = session.get(ImportFile, batch.file_sha256)
    if profile is None or stored is None:
        flash(request, "這個批次的來源格式或原始檔已經不在系統裡，請重新上傳。", "error")
        return RedirectResponse("/imports", status_code=303)

    try:
        parsed = parse_file(stored.content, profile.file_kind, profile.sheet_name,
                            profile.header_row, profile.sheet_index)
    except ParserError as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/imports", status_code=303)

    # 重做對照時用這批自己的快照當預設，不是又回去抓上一批的
    if batch.mapping_snapshot:
        pairs = {r["target_field"]: r.get("source_column") for r in batch.mapping_snapshot}
        default_source = "this_batch"
    else:
        pairs, default_source = default_pairs(session, profile, parsed.columns)

    return render(
        request,
        "imports/mapping.html",
        {
            "batch": batch,
            "profile": profile,
            "columns": parsed.columns,
            "mappings": profile.mappings,
            "pairs": pairs,
            "default_source": default_source,
            "identity_fields": IDENTITY_FIELDS,
            "unmapped": [m.target_field for m in profile.mappings
                         if not pairs.get(m.target_field)],
            "user": user,
        },
    )


@router.post("/{batch_id}/mapping")
async def confirm_mapping(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("import.upload"))],
    batch_id: int,
):
    """表單欄名是 pair_<內部欄位>，空字串 = 這欄不匯入。"""
    form = await request.form()
    pairs = {
        key[len("pair_"):]: (value.strip() or None)
        for key, value in form.items()
        if key.startswith("pair_") and isinstance(value, str)
    }

    try:
        result = apply_mapping(session, batch_id, pairs=pairs, actor=user.username)
    except ImportRejected as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/imports/{batch_id}/mapping", status_code=303)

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
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)


@router.get("/{batch_id}")
async def batch_detail(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("import.view"))], batch_id: int):
    batch = session.get(ImportBatch, batch_id)
    if batch is None:
        flash(request, f"找不到批次 #{batch_id}。", "error")
        return RedirectResponse("/imports", status_code=303)

    profile = session.get(SourceProfile, batch.profile_code)
    # 金額在 DB 是 micros 整數，顯示時要還原成人看得懂的金額
    # 顯示依據這批當時的快照，不是現在的 profile —— profile 之後被改過時，
    # 預覽頁要畫的是「這批當時怎麼讀的」。NULL 代表這道閘門之前的舊批次，
    # 退回讀 profile（不回填，回填等於編造它當時用了什麼）
    display = batch.mapping_snapshot or [
        {"target_field": m.target_field, "transform": m.transform,
         "display_name": m.display_name, "source_column": m.source_column}
        for m in profile.mappings
    ]
    money_fields = {
        row["target_field"] for row in display
        if (row.get("transform") or "").startswith("money")
    }
    # (key, 顯示文字)：key 是 normalized 的鍵，維持英文 snake_case；
    # 只有表頭文字換成中文。
    #
    # 拆欄位的 transform（紅利日）的 target_field 不是 normalized 的鍵，照它取值
    # 整欄都會畫成「—」—— 審核者是另一個人，按下確認前就只有這張表可以看，
    # 而那看起來像「來源是空的」。見 mapper.SPLIT_TRANSFORMS。
    fields = []
    for row in display:
        label = row.get("display_name") or row["target_field"]
        split_targets = SPLIT_TRANSFORMS.get((row.get("transform") or "").partition(":")[0])
        if split_targets is None:
            fields.append((row["target_field"], label))
            continue
        fields.extend(
            (f, f"{label}（{SPLIT_FIELD_LABELS[f]}）" if f in SPLIT_FIELD_LABELS else f)
            for f in split_targets
        )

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

    # decimal_text 讓解不出 Decimal 的值照原文進來（總表列 86 的 'HKD7.83651'
    # 是 Eda 標記「這列要人工指定匯率」的寫法）。進得來是對的，安靜地進來不是
    # —— 算報表時這些列會被擋住不發，審核者按確認之前就該知道有幾列、是哪幾列。
    #
    # 不綁任何專案的欄位名：條件是「這個欄位的 transform 寬容過」，不是「這欄
    # 叫匯率」。沒有 decimal_text 欄位的 profile 連查都不會查。
    tolerant_fields = {
        row["target_field"]: row.get("display_name") or row["target_field"]
        for row in display
        if (row.get("transform") or "").partition(":")[0] == "decimal_text"
    }
    tolerated: list[tuple[int, str, str]] = []
    if tolerant_fields:
        for record in session.scalars(
            select(RawRecord)
            .where(RawRecord.batch_id == batch_id)
            .order_by(RawRecord.source_row_number)
        ).all():
            for target, label in tolerant_fields.items():
                value = record.normalized.get(target)
                if value is None:
                    continue
                try:
                    Decimal(str(value))
                except InvalidOperation:
                    tolerated.append((record.source_row_number, label, str(value)))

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
            "tolerated": tolerated,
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
            actor_role=user.role,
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


@router.post("/{batch_id}/void")
async def void(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("import.void"))],
    batch_id: int,
    reason: Annotated[str, Form()] = "",
):
    """作廢已匯入的批次，讓同一個檔能用修好的欄位對照重匯一次。

    資料留著 —— 作廢的是「這次匯入」，不是它寫出來的數字，所以訊息要把這件事
    講明白，不然操作者會以為按下去資料就回到匯入前。
    """
    try:
        batch = void_import(session, batch_id, actor=user.username, reason=reason)
    except ImportRejected as exc:
        flash(request, str(exc), "error")
        return RedirectResponse(f"/imports/{batch_id}", status_code=303)

    session.commit()
    flash(
        request,
        f"批次 #{batch.id} 已作廢，{batch.filename} 可以重新匯入。"
        "已經寫進去的資料沒有變動，要更正請重匯一次蓋過去。",
        "info",
    )
    return RedirectResponse(f"/imports/{batch_id}", status_code=303)
