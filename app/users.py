"""帳號與角色管理。

Render 免費方案沒有 Shell，線上開不了帳號，所以這些動作必須有 Web 介面
（manage.py 那套只在本機對 Turso 有用）。

護欄寫在這裡不寫在模板：模板不畫按鈕只是體貼，真正不能發生的事要擋在
會被任何呼叫端經過的地方。
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.audit import record_action
from app.auth import hash_password, verify_password
from app.models import User
from app.permissions import ADMIN, ROLE_PERMS

MIN_PASSWORD_LENGTH = 10


class UserRejected(Exception):
    """這個帳號動作不被允許。由路由轉成 flash 訊息。"""


def list_users(session: Session) -> list[User]:
    return list(session.scalars(select(User).order_by(User.username)))


def validate_password(password: str, *, current_hash: str | None = None) -> None:
    """只管長度與「不能跟舊的一樣」。

    不做大小寫與符號的複雜度規則：那類規則擋不住真實攻擊，只會逼人把密碼
    寫在便利貼上。
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        raise UserRejected(f"密碼至少要 {MIN_PASSWORD_LENGTH} 個字元。")
    if current_hash is not None and verify_password(current_hash, password):
        raise UserRejected("新密碼不能跟舊的一樣。")


def _validate_role(role: str) -> None:
    if role not in ROLE_PERMS:
        raise UserRejected(f"沒有「{role}」這個角色。")


def _active_admin_count(session: Session) -> int:
    return session.scalar(
        select(func.count()).select_from(User).where(User.role == ADMIN, User.is_active)
    )


def _guard_last_admin(session: Session, target: User) -> None:
    """把最後一個能管帳號的人降級或停用，就沒有人能把他救回來了。"""
    if target.role == ADMIN and target.is_active and _active_admin_count(session) <= 1:
        raise UserRejected("系統至少要留一個啟用中的系統管理帳號。")


def create_user(
    session: Session,
    *,
    username: str,
    display_name: str,
    role: str,
    password: str,
    actor: str,
) -> User:
    username = username.strip()
    display_name = display_name.strip()
    if not username:
        raise UserRejected("帳號名稱不能空白。")
    if not display_name:
        raise UserRejected("顯示名稱不能空白。")
    _validate_role(role)
    validate_password(password)

    if session.scalar(select(User).where(User.username == username)) is not None:
        raise UserRejected(f"帳號 {username} 已經存在。")

    user = User(
        username=username,
        display_name=display_name,
        role=role,
        password_hash=hash_password(password),
        # 初始密碼是 admin 設的，他現在知道這組密碼 —— 本人登入後必須換掉
        must_change_password=True,
    )
    session.add(user)
    session.flush()
    record_action(
        session,
        actor=actor,
        action="user.created",
        object_type="user",
        object_id=str(user.id),
        detail={"username": username, "role": role},
    )
    return user


def change_role(session: Session, target: User, new_role: str, *, actor: str) -> User:
    _validate_role(new_role)
    if target.role == new_role:
        return target
    if target.username == actor and new_role != ADMIN:
        raise UserRejected("不能把自己降級 —— 請由另一個系統管理帳號操作。")
    if new_role != ADMIN:
        _guard_last_admin(session, target)

    old_role, target.role = target.role, new_role
    record_action(
        session,
        actor=actor,
        action="user.role_changed",
        object_type="user",
        object_id=str(target.id),
        detail={"username": target.username, "from": old_role, "to": new_role},
    )
    return target


def set_active(session: Session, target: User, active: bool, *, actor: str) -> User:
    if target.is_active == active:
        return target
    if not active:
        if target.username == actor:
            raise UserRejected("不能停用自己的帳號。")
        _guard_last_admin(session, target)

    target.is_active = active
    record_action(
        session,
        actor=actor,
        action="user.reactivated" if active else "user.deactivated",
        object_type="user",
        object_id=str(target.id),
        detail={"username": target.username},
    )
    return target


def reset_password(session: Session, target: User, password: str, *, actor: str) -> User:
    """admin 幫別人重設密碼。

    這件事本身就是繞過權責分離的缺口 —— 重設完就能登入成對方。擋不住，
    所以改成讓對方下次登入必須改密碼，密碼被動過一定會被發現。
    """
    if target.username == actor:
        # 重設會連帶設上 must_change_password，等於把自己關進改密碼頁。
        # 自己要換密碼走 /password，那裡會驗目前的密碼
        raise UserRejected("要換自己的密碼請用右上角的「改密碼」，不是重設。")
    validate_password(password)
    target.password_hash = hash_password(password)
    target.must_change_password = True
    record_action(
        session,
        actor=actor,
        action="user.password_reset",
        object_type="user",
        object_id=str(target.id),
        detail={"username": target.username},
    )
    return target


def change_own_password(session: Session, user: User, *, old: str, new: str) -> User:
    if not verify_password(user.password_hash, old):
        raise UserRejected("目前的密碼不正確。")
    validate_password(new, current_hash=user.password_hash)

    user.password_hash = hash_password(new)
    user.must_change_password = False
    record_action(
        session,
        actor=user.username,
        action="auth.password_changed",
        object_type="user",
        object_id=str(user.id),
    )
    return user
