"""設定／重設密碼用的一次性連結。

不建 token 表：token 自己帶著簽章與時間戳，而「只能用一次」是免費的 ——
payload 裡放簽出當下的密碼指紋，使用者設完新密碼指紋就變了，同一條連結
再點就對不上。這跟 auth.py 讓舊 cookie 失效是同一個機制。

代價是簽出去的連結在有效期內收不回來。要收回就停用那個帳號 —— 真的出事時
本來就該這麼做，而不是只作廢一條連結。
"""

from __future__ import annotations

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from sqlalchemy.orm import Session

from app.auth import password_fingerprint
from app.config import get_settings
from app.models import User

# salt 把這個用途跟 session cookie 的簽章隔開：同一把 secret_key 簽出來的
# 東西不該能在兩個情境之間互換
_SALT = "password-reset"


def _serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(get_settings().secret_key, salt=_SALT)


def make_token(user: User) -> str:
    return _serializer().dumps(
        {"uid": user.id, "fp": password_fingerprint(user.password_hash)}
    )


def reset_url(token: str) -> str:
    return f"{get_settings().base_url.rstrip('/')}/reset/{token}"


def load_token(session: Session, token: str) -> User | None:
    """五關都過才回使用者，任何一關不過一律回 None。

    不區分「簽章壞掉」「過期」「帳號被停用」—— 分了就是給人拿來探測帳號
    狀態的材料，而使用者看到不同訊息也做不了不同的事。
    """
    try:
        payload = _serializer().loads(token, max_age=get_settings().reset_token_max_age)
    except (BadSignature, SignatureExpired):
        return None

    if not isinstance(payload, dict):
        return None
    user = session.get(User, payload.get("uid"))
    if user is None or not user.is_active:
        return None
    if payload.get("fp") != password_fingerprint(user.password_hash):
        # 密碼在這條連結簽出去之後已經換過了 —— 連結用掉了，或是被更新的
        # 一條連結取代了
        return None
    return user
