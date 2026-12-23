"""帳號密碼登入。

資料含客戶 email 與交易帳號，所有頁面預設需登入（需求第 8 節）。
密碼用 argon2：它會自己管 salt，參數也能隨硬體調整，不需要我們自己拼。
"""

from __future__ import annotations

from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db import get_session
from app.models import User

_hasher = PasswordHasher()

SESSION_KEY = "user_id"


class NotAuthenticated(Exception):
    """未登入。由 main.py 的 handler 轉成導向登入頁。"""

    def __init__(self, next_url: str = "/") -> None:
        self.next_url = next_url


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def authenticate(session: Session, username: str, password: str) -> User | None:
    user = session.scalar(select(User).where(User.username == username))
    if user is None:
        # 即使帳號不存在也要跑一次雜湊，否則回應時間會洩漏帳號是否存在
        _hasher.hash(password)
        return None
    if not user.is_active or not verify_password(user.password_hash, password):
        return None

    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    return user


def login_session(request: Request, user: User) -> None:
    request.session.clear()  # 換人登入時不留上一個人的狀態
    request.session[SESSION_KEY] = user.id


def logout_session(request: Request) -> None:
    request.session.clear()


def get_current_user(
    request: Request, session: Annotated[Session, Depends(get_session)]
) -> User | None:
    user_id = request.session.get(SESSION_KEY)
    if user_id is None:
        return None
    user = session.get(User, user_id)
    if user is None or not user.is_active:
        # 帳號被停用或刪掉後，舊 cookie 不該還能用
        request.session.clear()
        return None
    return user


def require_user(
    request: Request, user: Annotated[User | None, Depends(get_current_user)]
) -> User:
    if user is None:
        raise NotAuthenticated(next_url=request.url.path)
    return user


CurrentUser = Annotated[User, Depends(require_user)]
DbSession = Annotated[Session, Depends(get_session)]
