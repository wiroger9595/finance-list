"""登入／登出。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app.audit import record_action
from app.auth import (
    DbSession,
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
    return RedirectResponse(target, status_code=303)


@router.post("/logout")
async def logout(request: Request, session: DbSession):
    user = request.session.get("user_id")
    if user:
        record_action(session, actor=str(user), action="auth.logout")
        session.commit()
    logout_session(request)
    return RedirectResponse("/login", status_code=303)
