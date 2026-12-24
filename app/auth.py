"""帳號密碼登入。

資料含客戶 email 與交易帳號，所有頁面預設需登入（需求第 8 節）。
密碼用 argon2：它會自己管 salt，參數也能隨硬體調整，不需要我們自己拼。
"""

from __future__ import annotations

import hashlib
from typing import Annotated

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_action
from app.db import get_session
from app.models import User

_hasher = PasswordHasher()

SESSION_KEY = "user_id"
# 登入當下那組密碼的指紋。session 是簽章 cookie，沒有伺服器端的 id 可以作廢，
# 所以改用「cookie 裡的指紋對不上現在的 password_hash 就失效」—— 改密碼或被
# admin 重設之後，先前發出去的 cookie 立刻全部不能用
SESSION_PW_KEY = "pw_fp"


class NotAuthenticated(Exception):
    """未登入。由 main.py 的 handler 轉成導向登入頁。"""

    def __init__(self, next_url: str = "/") -> None:
        self.next_url = next_url


class MustChangePassword(Exception):
    """密碼被 admin 重設過，改掉之前什麼都不能做。由 main.py 導向 /password。"""


class Forbidden(Exception):
    """登入了，但這個角色沒有這個權限。由 main.py 轉成 403 頁。

    帶著 user：403 頁 extends base.html，沒有 user 就畫不出導覽列，被擋下來
    的人會停在一個沒有任何出口的畫面。
    """

    def __init__(self, perm: str, user: User | None = None) -> None:
        self.perm = perm
        self.user = user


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
    # 密碼先驗，停用與否後判：短路的話停用帳號會明顯比較快回來，回應時間
    # 就洩漏了「這個帳號存在，只是被停用」
    password_ok = verify_password(user.password_hash, password)
    if not user.is_active or not password_ok:
        return None

    if _hasher.check_needs_rehash(user.password_hash):
        user.password_hash = hash_password(password)
    return user


def password_fingerprint(password_hash: str) -> str:
    """password_hash 的指紋。不放原文到 cookie 裡 —— 那等於把雜湊發給瀏覽器。"""
    return hashlib.sha256(password_hash.encode()).hexdigest()[:16]


def login_session(request: Request, user: User) -> None:
    request.session.clear()  # 換人登入時不留上一個人的狀態
    request.session[SESSION_KEY] = user.id
    request.session[SESSION_PW_KEY] = password_fingerprint(user.password_hash)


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
    if request.session.get(SESSION_PW_KEY) != password_fingerprint(user.password_hash):
        # 密碼在這張 cookie 發出去之後被改過。被盜用的 cookie 就是靠這一步
        # 失效的 —— 本人改密碼、或 admin 重設，都會把其他 session 一起踢掉
        request.session.clear()
        return None
    return user


def require_user(
    request: Request, user: Annotated[User | None, Depends(get_current_user)]
) -> User:
    if user is None:
        raise NotAuthenticated(next_url=request.url.path)
    return user


def require_ready_user(user: Annotated[User, Depends(require_user)]) -> User:
    """登入了，而且沒有被要求先改密碼。

    攔截放在這裡而不是 middleware：所有受保護的路由都經過這條依賴鏈
    （require_perm 也依賴它），middleware 反而要自己維護一張路徑清單。
    """
    if user.must_change_password:
        raise MustChangePassword()
    return user


# 一般路由用這個。/password 與 /logout 不能用 —— 會被自己的攔截擋成迴圈，
# 它們用底下那個 LoggedInUser
CurrentUser = Annotated[User, Depends(require_ready_user)]
LoggedInUser = Annotated[User, Depends(require_user)]
DbSession = Annotated[Session, Depends(get_session)]


def require_perm(perm: str):
    """產生一個「要有這個權限才放行」的依賴。

    用法是取代路由原本的 user 參數，不是多加一個：
        user: Annotated[User, Depends(require_perm("import.commit"))]

    不走 middleware 配路徑對照表：那張表跟實際路由是兩份東西，新增路由忘了
    登記就等於沒保護，而且失敗方向是預設放行。寫在路由上忘了就是漏，
    tests/test_rbac_routes.py 的覆蓋率測試會抓。
    """

    def _check(request: Request, user: CurrentUser, session: DbSession) -> User:
        if not user.can(perm):
            # 這裡自己 commit 是刻意偏離 audit.py 開頭那條慣例（「不自己
            # commit，讓呼叫端把動作和留痕放同一個交易」）—— 那條的前提是
            # 動作真的發生了。被擋下時沒有交易可以搭，不 commit 就什麼都不留
            record_action(
                session,
                actor=user.username,
                action="perm.denied",
                detail={"perm": perm, "path": request.url.path},
            )
            session.commit()
            raise Forbidden(perm, user)
        return user

    # 掛在函式上讓 tests/test_rbac_routes.py 掃得到 —— 那個覆蓋率測試是
    # 「新增路由忘了掛權限」的唯一防線
    _check.required_perm = perm
    return _check
