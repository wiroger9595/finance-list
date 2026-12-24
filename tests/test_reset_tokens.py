"""設定密碼連結的五道關卡。

這支 token 是唯一能在未登入狀態下換掉別人密碼的東西，所以每一關都要有
自己的測試 —— 任何一關失守都等於帳號可以被接管。
"""

from __future__ import annotations

from app.auth import hash_password
from app.config import get_settings
from app.reset_tokens import load_token, make_token, reset_url


def test_a_fresh_token_resolves_back_to_its_owner(session, make_user):
    target = make_user("wendy", role="reviewer")
    assert load_token(session, make_token(target)).id == target.id


def test_a_tampered_token_is_rejected(session, make_user):
    target = make_user("wendy", role="reviewer")
    token = make_token(target)

    # 改掉 payload 的任何一個字元，簽章就對不上
    broken = token[:-2] + ("ab" if not token.endswith("ab") else "cd")
    assert load_token(session, broken) is None
    assert load_token(session, "完全亂編的") is None


def test_an_expired_token_is_rejected(session, make_user, monkeypatch):
    target = make_user("wendy", role="reviewer")
    token = make_token(target)

    # max_age 設成負的，等同於「簽出來的當下就已經過期」。
    # 走環境變數不走 setattr：get_settings 有 lru_cache，改 instance 沒用
    monkeypatch.setenv("FL_RESET_TOKEN_MAX_AGE", "-1")
    get_settings.cache_clear()
    assert load_token(session, token) is None


def test_a_used_token_cannot_be_used_again(session, make_user):
    """一次性不是靠旗標，是靠密碼指紋 —— 密碼換了，舊連結自然對不上。"""
    target = make_user("wendy", role="reviewer")
    token = make_token(target)

    target.password_hash = hash_password("a-brand-new-password")
    session.commit()

    assert load_token(session, token) is None


def test_a_deactivated_account_cannot_use_its_link(session, make_user):
    """停用帳號是收回已發出連結的唯一手段，那它就必須真的收得回來。"""
    target = make_user("wendy", role="reviewer")
    token = make_token(target)

    target.is_active = False
    session.commit()

    assert load_token(session, token) is None


def test_a_deleted_account_cannot_use_its_link(session, make_user):
    target = make_user("wendy", role="reviewer")
    token = make_token(target)

    session.delete(target)
    session.commit()

    assert load_token(session, token) is None


def test_reset_url_is_absolute(monkeypatch):
    # 信裡的相對路徑點不開 —— 一定要帶 host
    monkeypatch.setenv("FL_BASE_URL", "https://finance.example.com/")
    get_settings.cache_clear()
    assert reset_url("abc") == "https://finance.example.com/reset/abc"
    get_settings.cache_clear()
