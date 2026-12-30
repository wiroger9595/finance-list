"""帳號與角色管理。

Render 免費方案沒有 Shell，線上開不了帳號，所以這些動作必須有 Web 介面
（manage.py 那套只在本機對 Turso 有用）。

護欄寫在這裡不寫在模板：模板不畫按鈕只是體貼，真正不能發生的事要擋在
會被任何呼叫端經過的地方。
"""

from __future__ import annotations

import hashlib
import secrets

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import avatars
from app.audit import record_action
from app.auth import hash_password, verify_password
from app.models import User, UserAvatar, utcnow
from app.permissions import ADMIN, ROLE_PERMS
from app.reset_tokens import make_token, reset_url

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
    email: str,
    role: str,
    actor: str,
) -> User:
    """建立帳號。不設密碼 —— 密碼由本人透過寄出去的連結自己設定。

    admin 從頭到尾不知道任何人的密碼，權責分離才不會被「我有你的密碼」
    這件事繞過去。
    """
    username = username.strip()
    display_name = display_name.strip()
    email = email.strip()
    if not username:
        raise UserRejected("帳號名稱不能空白。")
    if not display_name:
        raise UserRejected("顯示名稱不能空白。")
    if not email:
        raise UserRejected("email 不能空白 —— 設定密碼的連結要寄給他。")
    _validate_role(role)

    if session.scalar(select(User).where(User.username == username)) is not None:
        raise UserRejected(f"帳號 {username} 已經存在。")

    user = User(
        username=username,
        display_name=display_name,
        email=email,
        role=role,
        # 放一組沒有人知道的密碼。不留空字串 —— 那會讓 password_hash 變成
        # 一個可以被猜中的已知值
        password_hash=hash_password(secrets.token_urlsafe(32)),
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


def set_email(session: Session, target: User, email: str, *, actor: str) -> User:
    """補既有帳號的 email。沒有它就寄不出設定密碼的連結。"""
    email = email.strip()
    if not email:
        raise UserRejected("email 不能空白。")

    old_email, target.email = target.email, email
    record_action(
        session,
        actor=actor,
        action="user.email_changed",
        object_type="user",
        object_id=str(target.id),
        detail={"username": target.username, "from": old_email, "to": email},
    )
    return target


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


def issue_reset_link(session: Session, target: User, *, actor: str) -> str:
    """簽一條設定密碼的連結給某個帳號，回傳網址。這裡不寄信，寄信是路由的事。

    刻意不動 target 的任何欄位：簽 token 沒有副作用，所以信寄失敗時不會留下
    「密碼已經換了但人收不到信」的半套狀態。
    """
    if target.username == actor:
        # 自己換密碼走 /password，那裡會驗目前的密碼
        raise UserRejected("要換自己的密碼請用右上角的「改密碼」。")
    if not target.email:
        raise UserRejected(
            f"{target.username} 還沒有 email，連結寄不出去。請先補上 email。"
        )

    record_action(
        session,
        actor=actor,
        action="user.reset_link_sent",
        object_type="user",
        object_id=str(target.id),
        detail={"username": target.username},
    )
    return reset_url(make_token(target))


def set_password_with_token(session: Session, user: User, new_password: str) -> User:
    """使用者拿著連結設定自己的密碼。

    呼叫端必須先用 reset_tokens.load_token 驗過 token。密碼一換，指紋就變，
    那條連結同時失效 —— 一次性是這樣來的，不是靠一張 used 旗標。
    """
    validate_password(new_password, current_hash=user.password_hash)

    user.password_hash = hash_password(new_password)
    user.must_change_password = False
    record_action(
        session,
        actor=user.username,
        action="auth.password_set",
        object_type="user",
        object_id=str(user.id),
    )
    return user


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


# ─── 自己改自己的（帳號設定頁）──────────────────────────────────────────

# 顯示名稱的長度上限，跟 User.display_name 的欄位寬度一致
MAX_DISPLAY_NAME = 128


def change_own_display_name(session: Session, user: User, new_name: str) -> User:
    """改自己的顯示名稱。

    不碰 username 也不碰 email：前者是登入用的身分，後者是重設密碼連結的
    收件地址 —— 自己改得了 email 就等於自己接管得了帳號。那兩個留給 admin。

    留痕：留痕看的是「誰做了什麼」，名字改掉之後 actor 欄位裡的 username
    還是對的，但畫面上顯示的人名會對不起來，所以要記得住改之前叫什麼。
    """
    new_name = new_name.strip()
    if not new_name:
        raise UserRejected("顯示名稱不能空白。")
    if len(new_name) > MAX_DISPLAY_NAME:
        raise UserRejected(f"顯示名稱最多 {MAX_DISPLAY_NAME} 個字。")
    if new_name == user.display_name:
        return user

    old_name, user.display_name = user.display_name, new_name
    record_action(
        session,
        actor=user.username,
        action="user.display_name_changed",
        object_type="user",
        object_id=str(user.id),
        detail={"from": old_name, "to": new_name},
    )
    return user


def set_own_avatar(session: Session, user: User, raw: bytes) -> User:
    """換自己的頭像。raw 是上傳的原始位元組，縮圖與驗證在 avatars 裡做。

    token 是處理後內容的雜湊，網址帶著它 —— 換了圖網址必換（看得到新的），
    同一張圖重傳網址不變（不用重抓）。
    """
    content = avatars.process(raw)
    token = hashlib.sha256(content).hexdigest()[:16]

    existing = session.get(UserAvatar, user.id)
    if existing is None:
        session.add(
            UserAvatar(user_id=user.id, content=content,
                       content_type=avatars.CONTENT_TYPE)
        )
    else:
        existing.content = content
        existing.content_type = avatars.CONTENT_TYPE
        existing.updated_at = utcnow()
    user.avatar_token = token
    record_action(
        session,
        actor=user.username,
        action="user.avatar_changed",
        object_type="user",
        object_id=str(user.id),
        detail={"bytes": len(content), "token": token},
    )
    return user


def clear_own_avatar(session: Session, user: User) -> User:
    """拿掉頭像，回到用名字第一個字畫的那個圓。"""
    existing = session.get(UserAvatar, user.id)
    # 本來就沒有頭像：什麼也沒改，留痕記的是發生過的事，寫下去只會讓日後
    # 翻紀錄的人去找一張不存在的圖
    if existing is None and user.avatar_token is None:
        return user

    if existing is not None:
        session.delete(existing)
    user.avatar_token = None
    record_action(
        session,
        actor=user.username,
        action="user.avatar_cleared",
        object_type="user",
        object_id=str(user.id),
    )
    return user
