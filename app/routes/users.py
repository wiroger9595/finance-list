"""帳號與角色管理。只有系統管理角色進得來。

整個 router 掛同一個權限，所以不會有「新增端點忘了擋」的縫。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import users
from app.auth import DbSession, require_perm
from app.config import get_settings
from app.errors import is_unique_violation
from app.mailer import (
    MailFailed,
    Mailer,
    get_mailer,
    mask,
    reset_email,
    welcome_email,
)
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
MailerDep = Annotated[Mailer, Depends(get_mailer)]


def _deliver(mailer: Mailer, target: User, url: str, compose) -> None:
    hours = get_settings().reset_token_max_age // 3600
    subject, body = compose(target.display_name, url, hours)
    mailer.send(to=target.email, subject=subject, body=body)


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
    mailer: MailerDep,
    username: Annotated[str, Form()],
    display_name: Annotated[str, Form()],
    email: Annotated[str, Form()],
    role: Annotated[str, Form()],
):
    try:
        created = users.create_user(
            session,
            username=username,
            display_name=display_name,
            email=email,
            role=role,
            actor=user.username,
        )
        url = users.issue_reset_link(session, created, actor=user.username)
        _deliver(mailer, created, url, welcome_email)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()
    except MailFailed as exc:
        # 整筆退掉而不是留下一個沒人收得到連結的帳號 —— 那種帳號誰都登不進去，
        # 而且會卡住 username 讓人以為已經開好了
        session.rollback()
        flash(request, f"帳號沒有建立，因為信寄不出去：{exc}", "error")
        return _back()
    except Exception as exc:  # noqa: BLE001 —— 只認唯一約束，其他照樣往上拋
        session.rollback()
        if not is_unique_violation(exc):
            raise
        flash(request, f"帳號 {username} 已經存在。", "error")
        return _back()

    flash(
        request,
        f"已建立 {created.username}（{ROLE_NAMES[created.role]}），"
        f"設定密碼的連結已寄到 {mask(created.email)}。",
        "success",
    )
    return _back()


@router.post("/{user_id}/email")
async def set_email(
    request: Request,
    session: DbSession,
    user: AdminUser,
    user_id: int,
    email: Annotated[str, Form()],
):
    target = session.get(User, user_id)
    if target is None:
        flash(request, "找不到這個帳號。", "error")
        return _back()

    try:
        users.set_email(session, target, email, actor=user.username)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()

    flash(request, f"{target.username} 的 email 已更新。", "success")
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


@router.post("/{user_id}/reset")
async def send_reset_link(
    request: Request,
    session: DbSession,
    user: AdminUser,
    mailer: MailerDep,
    user_id: int,
):
    target = session.get(User, user_id)
    if target is None:
        flash(request, "找不到這個帳號。", "error")
        return _back()

    try:
        url = users.issue_reset_link(session, target, actor=user.username)
        _deliver(mailer, target, url, reset_email)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _back()
    except MailFailed as exc:
        # 簽 token 沒有副作用，所以這裡沒有「密碼換了但信沒到」的半套狀態，
        # 退掉稽核紀錄就乾淨了 —— 沒寄出去的事不該留下「已寄出」的痕跡
        session.rollback()
        flash(request, f"信沒寄出去：{exc}", "error")
        return _back()

    flash(
        request,
        f"設定密碼的連結已寄到 {mask(target.email)}，"
        f"{get_settings().reset_token_max_age // 3600} 小時內有效。",
        "success",
    )
    return _back()
