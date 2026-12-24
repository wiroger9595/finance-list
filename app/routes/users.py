"""帳號與角色管理。只有系統管理角色進得來。

整個 router 掛同一個權限，所以不會有「新增端點忘了擋」的縫。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import users
from app.auth import DbSession, require_perm
from app.errors import is_unique_violation
from app.models import User
from app.permissions import ROLE_NAMES
from app.web import flash, render

router = APIRouter(
    prefix="/users",
    dependencies=[Depends(require_perm("user.manage"))],
)

# router 層的 dependency 只負責擋，拿不到 user 物件；需要知道「操作者是誰」
# 的端點還是得自己宣告一次
AdminUser = Annotated[User, Depends(require_perm("user.manage"))]


def _back() -> RedirectResponse:
    return RedirectResponse("/users", status_code=303)


@router.get("")
async def list_accounts(request: Request, session: DbSession, user: AdminUser):
    return render(
        request,
        "users/list.html",
        {
            "accounts": users.list_users(session),
            "role_names": ROLE_NAMES,
            "min_password_length": users.MIN_PASSWORD_LENGTH,
            "user": user,
        },
    )


@router.post("")
async def create_account(
    request: Request,
    session: DbSession,
    user: AdminUser,
    username: Annotated[str, Form()],
    display_name: Annotated[str, Form()],
    role: Annotated[str, Form()],
    password: Annotated[str, Form()],
):
    try:
        created = users.create_user(
            session,
            username=username,
            display_name=display_name,
            role=role,
            password=password,
            actor=user.username,
        )
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()
    except Exception as exc:  # noqa: BLE001 —— 只認唯一約束，其他照樣往上拋
        session.rollback()
        if not is_unique_violation(exc):
            raise
        flash(request, f"帳號 {username} 已經存在。", "error")
        return _back()

    flash(
        request,
        f"已建立 {created.username}（{ROLE_NAMES[created.role]}）。"
        "請把初始密碼交給本人，他第一次登入時必須自己改掉。",
        "success",
    )
    return _back()


@router.post("/{user_id}/role")
async def change_role(
    request: Request,
    session: DbSession,
    user: AdminUser,
    user_id: int,
    role: Annotated[str, Form()],
):
    target = session.get(User, user_id)
    if target is None:
        flash(request, "找不到這個帳號。", "error")
        return _back()

    try:
        users.change_role(session, target, role, actor=user.username)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()

    flash(request, f"{target.username} 的角色改成「{ROLE_NAMES[role]}」。", "success")
    return _back()


@router.post("/{user_id}/active")
async def set_active(
    request: Request,
    session: DbSession,
    user: AdminUser,
    user_id: int,
    active: Annotated[str | None, Form()] = None,
):
    target = session.get(User, user_id)
    if target is None:
        flash(request, "找不到這個帳號。", "error")
        return _back()

    want_active = active is not None
    try:
        users.set_active(session, target, want_active, actor=user.username)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()

    flash(
        request,
        f"{target.username} 已{'啟用' if want_active else '停用'}。",
        "success" if want_active else "info",
    )
    return _back()


@router.post("/{user_id}/password")
async def reset_password(
    request: Request,
    session: DbSession,
    user: AdminUser,
    user_id: int,
    password: Annotated[str, Form()],
):
    target = session.get(User, user_id)
    if target is None:
        flash(request, "找不到這個帳號。", "error")
        return _back()

    try:
        users.reset_password(session, target, password, actor=user.username)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()

    flash(
        request,
        f"{target.username} 的密碼已重設，他下次登入必須自己改掉。",
        "success",
    )
    return _back()
