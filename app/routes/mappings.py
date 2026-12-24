"""來源格式與欄位對照設定。

Eda 改欄名或改格式時，改這裡的設定就好 —— 這一頁存在的目的就是讓格式變動
不必動程式碼（需求第 4 節）。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import func, select

from app.audit import record_action
from app.auth import DbSession, require_perm
from app.errors import is_unique_violation
from app.importing.mapper import TRANSFORMS
from app.importing.parser import EXCEL_KINDS

# 設定頁能選的檔案類型。解析端對應 parser.EXCEL_KINDS，兩邊一起改
FILE_KINDS = ("csv",) + EXCEL_KINDS
# 這個來源的每列是什麼。commit 靠它決定寫進 contract 還是 bonus_period
RECORD_KINDS = ("contract", "bonus_period")
RECORD_KIND_LABELS = {"contract": "合約（總表）", "bonus_period": "期間發放（週表）"}
from app.models import FieldMapping, ImportBatch, SourceProfile, User
from app.web import flash, render

router = APIRouter(prefix="/mappings")


@router.get("")
async def list_profiles(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("mapping.view"))]):
    profiles = session.scalars(select(SourceProfile).order_by(SourceProfile.name)).all()
    counts = dict(
        session.execute(
            select(ImportBatch.profile_code, func.count(ImportBatch.id)).group_by(
                ImportBatch.profile_code
            )
        ).all()
    )
    return render(
        request,
        "mappings/list.html",
        {
            "profiles": profiles,
            "counts": counts,
            "file_kinds": FILE_KINDS,
            "record_kinds": RECORD_KINDS,
            "record_kind_labels": RECORD_KIND_LABELS,
            "user": user,
        },
    )


@router.post("")
async def create_profile(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("mapping.edit"))],
    code: Annotated[str, Form()],
    name: Annotated[str, Form()],
    file_kind: Annotated[str, Form()],
    sheet_name: Annotated[str, Form()] = "",
    sheet_index: Annotated[str, Form()] = "",
    header_row: Annotated[int, Form()] = 1,
    record_kind: Annotated[str, Form()] = "contract",
):
    code = code.strip()
    if file_kind not in FILE_KINDS:
        flash(request, f"檔案類型只能是 {' / '.join(FILE_KINDS)}。", "error")
        return RedirectResponse("/mappings", status_code=303)
    if record_kind not in RECORD_KINDS:
        flash(
            request,
            "「每列是什麼」只能是 "
            + " / ".join(f"{k}（{RECORD_KIND_LABELS[k]}）" for k in RECORD_KINDS)
            + "。",
            "error",
        )
        return RedirectResponse("/mappings", status_code=303)
    if header_row < 1:
        flash(request, "標題列號要從 1 開始。", "error")
        return RedirectResponse("/mappings", status_code=303)
    # 空字串 = 沒設定；負索引要收（-1 = 最後一張工作表）
    index_text = sheet_index.strip()
    parsed_index: int | None = None
    if index_text:
        try:
            parsed_index = int(index_text)
        except ValueError:
            flash(request, f"工作表索引要是整數，收到「{index_text}」。", "error")
            return RedirectResponse("/mappings", status_code=303)

    if session.get(SourceProfile, code) is not None:
        flash(request, f"代號「{code}」已經存在。", "error")
        return RedirectResponse("/mappings", status_code=303)

    session.add(
        SourceProfile(
            code=code,
            name=name.strip(),
            file_kind=file_kind,
            sheet_name=sheet_name.strip() or None,
            sheet_index=parsed_index,
            header_row=header_row,
            record_kind=record_kind,
        )
    )
    record_action(
        session, actor=user.username, action="profile.create", object_type="source_profile",
        object_id=code,
    )
    session.commit()
    flash(request, f"已新增來源格式「{name}」，接著設定欄位對照。", "success")
    return RedirectResponse(f"/mappings/{code}", status_code=303)


@router.get("/{code}")
async def profile_detail(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("mapping.view"))], code: str):
    profile = session.get(SourceProfile, code)
    if profile is None:
        flash(request, f"找不到來源格式「{code}」。", "error")
        return RedirectResponse("/mappings", status_code=303)
    committed = session.scalar(
        select(func.count(ImportBatch.id)).where(
            ImportBatch.profile_code == code, ImportBatch.status == "committed"
        )
    )
    return render(
        request,
        "mappings/detail.html",
        {
            "profile": profile,
            "transforms": TRANSFORMS,
            "record_kind_labels": RECORD_KIND_LABELS,
            "committed_count": committed,
            "user": user,
        },
    )


@router.post("/{code}/settings")
async def update_profile(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("mapping.edit"))],
    code: str,
    name: Annotated[str, Form()],
    record_kind: Annotated[str, Form()],
    notes: Annotated[str, Form()] = "",
    is_active: Annotated[str | None, Form()] = None,
):
    """改來源格式的設定。

    record_kind 設錯時原本只能刪掉重建，但一旦有匯入批次就刪不掉（FK 指著它）。
    notes 則一直是個沒有任何地方寫得進去的欄位。
    """
    profile = session.get(SourceProfile, code)
    if profile is None:
        flash(request, f"找不到來源格式「{code}」。", "error")
        return RedirectResponse("/mappings", status_code=303)
    if record_kind not in RECORD_KINDS:
        flash(
            request,
            "「每列是什麼」只能是 "
            + " / ".join(f"{k}（{RECORD_KIND_LABELS[k]}）" for k in RECORD_KINDS)
            + "。",
            "error",
        )
        return RedirectResponse(f"/mappings/{code}", status_code=303)

    profile.name = name.strip() or profile.name
    profile.record_kind = record_kind
    profile.notes = notes.strip() or None
    profile.is_active = is_active is not None
    record_action(
        session, actor=user.username, action="profile.update",
        object_type="source_profile", object_id=code,
        detail={"record_kind": record_kind, "is_active": profile.is_active},
    )
    session.commit()
    flash(request, f"已更新「{profile.name}」的設定。", "success")
    return RedirectResponse(f"/mappings/{code}", status_code=303)


@router.post("/{code}/fields")
async def add_field(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("mapping.edit"))],
    code: str,
    source_column: Annotated[str, Form()],
    target_field: Annotated[str, Form()],
    display_name: Annotated[str, Form()] = "",
    transform: Annotated[str, Form()] = "text",
    required: Annotated[str | None, Form()] = None,
):
    profile = session.get(SourceProfile, code)
    if profile is None:
        flash(request, f"找不到來源格式「{code}」。", "error")
        return RedirectResponse("/mappings", status_code=303)

    kind = transform.split(":", 1)[0]
    if kind not in TRANSFORMS:
        flash(request, f"未知的轉換方式「{transform}」。", "error")
        return RedirectResponse(f"/mappings/{code}", status_code=303)

    session.add(
        FieldMapping(
            profile_code=code,
            source_column=source_column.strip(),
            target_field=target_field.strip(),
            display_name=display_name.strip() or None,
            transform=transform.strip(),
            required=required is not None,
            sort_order=len(profile.mappings),
        )
    )
    try:
        session.commit()
    except Exception as exc:
        session.rollback()
        if not is_unique_violation(exc):
            raise
        flash(request, "這個來源欄名或內部欄位名已經對照過了。", "error")
        return RedirectResponse(f"/mappings/{code}", status_code=303)

    flash(request, f"已新增對照：{source_column} → {target_field}", "success")
    return RedirectResponse(f"/mappings/{code}", status_code=303)


@router.post("/{code}/fields/{field_id}/delete")
async def delete_field(
    request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("mapping.edit"))], code: str, field_id: int
):
    mapping = session.get(FieldMapping, field_id)
    if mapping is None or mapping.profile_code != code:
        flash(request, "找不到這筆對照設定。", "error")
        return RedirectResponse(f"/mappings/{code}", status_code=303)

    record_action(
        session, actor=user.username, action="mapping.delete", object_type="field_mapping",
        object_id=str(field_id),
        detail={"source_column": mapping.source_column, "target_field": mapping.target_field},
    )
    session.delete(mapping)
    session.commit()
    flash(request, f"已刪除對照：{mapping.source_column}", "info")
    return RedirectResponse(f"/mappings/{code}", status_code=303)
