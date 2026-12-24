"""匯出紀錄：看誰在什麼時候帶走了哪一批資料，並人工確認是否已上傳 CRM。

與 /imports 對稱。這一頁回答的是「我手上這個檔是哪一次匯出的、上傳過沒有」——
在 crm_movement 那層的防重做好之前，這是唯一能避免同一筆錢上傳兩次的方法，
所以狀態要顯眼，不能只是一個灰字。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select

from app import exports
from app.auth import DbSession, require_perm
from app.crm import AMOUNT_FIELDS
from app.models import ExportRecord, User
from app.web import flash, render

router = APIRouter(prefix="/exports")

LIST_LIMIT = 200

KIND_LABELS = {exports.CRM: "CRM 出入金", exports.DATA: "資料匯出"}
SOURCE_LABELS = {"periods": "週表", "contracts": "總表", "crm": "週表"}
STATUS_LABELS = {
    exports.GENERATED: "已產生",
    exports.CONFIRMED: "已確認上傳",
    exports.VOIDED: "已作廢",
}


@router.get("")
async def list_exports(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("export.view"))]):
    rows = session.scalars(
        select(ExportRecord).order_by(ExportRecord.created_at.desc()).limit(LIST_LIMIT)
    ).all()
    return render(
        request,
        "exports/list.html",
        {
            "rows": rows,
            "user": user,
            "kind_labels": KIND_LABELS,
            "source_labels": SOURCE_LABELS,
            "status_labels": STATUS_LABELS,
            "amount_labels": AMOUNT_FIELDS,
            "limit": LIST_LIMIT,
            "truncated": len(rows) == LIST_LIMIT,
        },
    )


@router.post("/{code}/confirm")
async def confirm(request: Request, session: DbSession, user: Annotated[User, Depends(require_perm("export.confirm"))], code: str):
    record = session.scalar(select(ExportRecord).where(ExportRecord.code == code))
    if record is None:
        flash(request, f"找不到匯出紀錄 {code}。", "error")
        return RedirectResponse("/exports", status_code=303)

    # 模板只對 CRM 匯出畫按鈕，但端點自己也要擋：把一份給人看的報表標成
    # 「已確認上傳 CRM」，對帳時它會被當成一個 CRM 批次
    if record.kind != exports.CRM:
        flash(request, f"{code} 不是 CRM 出入金匯出，沒有「上傳 CRM」這件事。", "error")
        return RedirectResponse("/exports", status_code=303)

    try:
        exports.confirm_uploaded(session, record, actor=user.username)
    except exports.AlreadyConfirmed as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/exports", status_code=303)

    session.commit()
    flash(request, f"{code} 已標記為上傳 CRM，記在你名下。", "success")
    return RedirectResponse("/exports", status_code=303)


@router.post("/{code}/void")
async def void(
    request: Request,
    session: DbSession,
    user: Annotated[User, Depends(require_perm("export.void"))],
    code: str,
    reason: Annotated[str, Form()] = "",
):
    record = session.scalar(select(ExportRecord).where(ExportRecord.code == code))
    if record is None:
        flash(request, f"找不到匯出紀錄 {code}。", "error")
        return RedirectResponse("/exports", status_code=303)

    try:
        exports.void(session, record, actor=user.username, reason=reason)
    except exports.CannotVoid as exc:
        flash(request, str(exc), "error")
        return RedirectResponse("/exports", status_code=303)

    session.commit()
    flash(
        request,
        f"{code} 已作廢，它帶走的 {record.row_count} 列回到「尚未匯出」，可以重新匯出。",
        "info",
    )
    return RedirectResponse("/exports", status_code=303)
