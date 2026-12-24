"""登入／登出。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import reset_tokens, users
from app.audit import record_action
from app.auth import (
    DbSession,
    LoggedInUser,
    authenticate,
    get_current_user,
    login_session,
    logout_session,
)
from app.models import User
from app.web import flash, render

router = APIRouter()


def safe_next(value: str | None) -> str:
    """只允許站內路徑，擋掉 ?next=//evil.example 這種開放導向。"""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    return value


@router.get("/login")
async def login_form(
    request: Request,
    user: Annotated[User | None, Depends(get_current_user)],
    next: str = "/",
):
    target = safe_next(next)
    if user is not None:
        return RedirectResponse(target, status_code=303)
    return render(request, "auth/login.html", {"next": target})


@router.post("/login")
async def login(
    request: Request,
    session: DbSession,
    username: Annotated[str, Form()],
    password: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/",
):
    target = safe_next(next)
    user = authenticate(session, username.strip(), password)
    if user is None:
        # 登入失敗也要留痕：有人在猜密碼時這是唯一看得出來的地方
        record_action(session, actor=username.strip()[:64], action="auth.login_failed")
        session.commit()
        flash(request, "帳號或密碼不正確。", "error")
        return render(request, "auth/login.html", {"next": target})

    login_session(request, user)
    record_action(session, actor=user.username, action="auth.login")
    session.commit()
    if user.must_change_password:
        return RedirectResponse("/password", status_code=303)
    return RedirectResponse(target, status_code=303)


@router.get("/password")
async def password_form(request: Request, user: LoggedInUser):
    # 用 LoggedInUser 不用 CurrentUser：被要求改密碼的人會被 CurrentUser
    # 攔下來導回這一頁，變成無窮迴圈
    return render(request, "auth/password.html", {"user": user})


@router.post("/password")
async def change_password(
    request: Request,
    session: DbSession,
    user: LoggedInUser,
    old_password: Annotated[str, Form()],
    new_password: Annotated[str, Form()],
):
    try:
        users.change_own_password(session, user, old=old_password, new=new_password)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return render(request, "auth/password.html", {"user": user})

    # 重發自己這張 cookie：指紋跟著新的 password_hash 走，不然下一個請求
    # 會被 get_current_user 當成舊 cookie 踢掉。其他裝置上的 session 就是
    # 要這樣失效的，只有操作中的這一張要補回來
    login_session(request, user)
    flash(request, "密碼已更新。", "success")
    return RedirectResponse("/", status_code=303)


# 設定／重設密碼的連結。未登入可達 —— 收到連結的人正是登不進來的那個人
_BAD_LINK = "連結無效或已過期，請再找系統管理員要一條新的。"


@router.get("/reset/{token}")
async def reset_form(request: Request, session: DbSession, token: str):
    target = reset_tokens.load_token(session, token)
    if target is None:
        flash(request, _BAD_LINK, "error")
        return RedirectResponse("/login", status_code=303)
    return render(request, "auth/reset.html", {"account": target, "token": token})


@router.post("/reset/{token}")
async def reset_submit(
    request: Request,
    session: DbSession,
    token: str,
    new_password: Annotated[str, Form()],
):
    # 每次都重新驗一遍：表單停在瀏覽器裡的這段時間，連結可能已經過期或被用掉
    target = reset_tokens.load_token(session, token)
    if target is None:
        flash(request, _BAD_LINK, "error")
        return RedirectResponse("/login", status_code=303)

    try:
        users.set_password_with_token(session, target, new_password)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return render(request, "auth/reset.html", {"account": target, "token": token})

    # 不自動登入：密碼剛設好，讓他真的用一次新密碼，確認自己記得
    flash(request, "密碼已設定，請用新密碼登入。", "success")
    return RedirectResponse("/login", status_code=303)


@router.post("/logout")
async def logout(
    request: Request,
    session: DbSession,
    user: Annotated[User | None, Depends(get_current_user)],
):
    # 稽核一律記 username —— 記 session 裡那個數字 id 的話，這一種紀錄就跟
    # 其他動作對不起來，帳號改名或刪掉之後更是再也解不出是誰
    if user is not None:
        record_action(session, actor=user.username, action="auth.logout")
        session.commit()
    logout_session(request)
    return RedirectResponse("/login", status_code=303)
