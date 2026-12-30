"""登入／登出。"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from app import avatars, reset_tokens, users
from app.audit import record_action
from app.auth import (
    DbSession,
    LoggedInUser,
    authenticate,
    get_current_user,
    login_session,
    logout_session,
)
from app.models import User, UserAvatar
from app.permissions import ROLE_NAMES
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
        return RedirectResponse("/account", status_code=303)
    return RedirectResponse(target, status_code=303)


def _account_context(user: User) -> dict:
    """帳號設定頁的 context。GET 與 POST 失敗時都要，各組一份遲早會少一個鍵。"""
    return {
        "user": user,
        "role_names": ROLE_NAMES,
        "min_password_length": users.MIN_PASSWORD_LENGTH,
        "max_display_name": users.MAX_DISPLAY_NAME,
        "avatar_size": avatars.SIZE,
        "max_avatar_mb": avatars.MAX_UPLOAD_BYTES // (1024 * 1024),
    }


@router.get("/account")
async def account_page(request: Request, user: LoggedInUser):
    """自己的帳號。路徑與 POST /password 不同名是刻意的 —— 這一頁是「我的帳號」，
    改密碼只是它裡面的一個動作，網址叫 /password 的話日後加第二個動作就卡住。

    用 LoggedInUser 不用 CurrentUser：被要求改密碼的人會被 CurrentUser
    攔下來導回這一頁，變成無窮迴圈。
    """
    return render(request, "auth/account.html", _account_context(user))


@router.post("/account/name")
async def change_display_name(
    request: Request,
    session: DbSession,
    user: LoggedInUser,
    display_name: Annotated[str, Form()] = "",
):
    """改自己的顯示名稱。只有名字 —— 帳號與 email 留給 admin。"""
    try:
        users.change_own_display_name(session, user, display_name)
        session.commit()
    except users.UserRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return render(request, "auth/account.html", _account_context(user))

    flash(request, "顯示名稱已更新。", "success")
    return RedirectResponse("/account", status_code=303)


@router.post("/account/avatar")
async def upload_avatar(
    request: Request,
    session: DbSession,
    user: LoggedInUser,
    avatar: Annotated[UploadFile, File()],
):
    """換頭像。縮圖與驗證在 app/avatars.py，這裡只負責收檔與回話。"""
    try:
        users.set_own_avatar(session, user, await avatar.read())
        session.commit()
    except (avatars.BadAvatar, users.UserRejected) as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return render(request, "auth/account.html", _account_context(user))

    flash(request, "頭像已更新。", "success")
    return RedirectResponse("/account", status_code=303)


@router.post("/account/avatar/clear")
async def remove_avatar(request: Request, session: DbSession, user: LoggedInUser):
    users.clear_own_avatar(session, user)
    session.commit()
    flash(request, "已移除頭像。", "info")
    return RedirectResponse("/account", status_code=303)


@router.get("/account/avatar/{user_id}/{token}")
async def avatar_image(session: DbSession, user: LoggedInUser, user_id: int, token: str):
    """頭像圖檔。

    網址帶 user_id 是因為導覽列以外還要畫別人的（帳號管理那一頁）；帶 token
    （內容雜湊）是為了讓瀏覽器 cache 得住又換得掉 —— 換了圖就是另一個網址，
    所以這一條可以放心 immutable。token 本身不做比對：它是 cache 的鍵不是
    鑰匙，認證靠的是登入。

    要登入才看得到：頭像是人臉，跟姓名帳號一樣是個資，不該是公開網址。
    """
    row = session.get(UserAvatar, user_id)
    if row is None:
        # 沒有頭像不是錯誤（多數帳號都沒有），但也不該回 200 的空身體 ——
        # <img> 會畫成破圖，而模板本來就該走 initials 那條路
        raise HTTPException(status_code=404)
    return Response(
        content=row.content,
        media_type=row.content_type,
        headers={"cache-control": "private, max-age=31536000, immutable"},
    )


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
        return render(request, "auth/account.html", _account_context(user))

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
