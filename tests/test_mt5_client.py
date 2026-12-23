"""Client 層：金額在 MT5 邊界的轉換，以及刻意不實作的那些操作。

金額那幾條是整套整數運算的收尾。前面 money.py 擋掉 float 擋得很徹底，但 Web API
回來的 JSON number 進到 Python 就是 float —— 邊界沒接好，前面做的全白費。
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.models import utcnow
from app.money import to_micros
from app.mt5.client import (
    COMMENT_MAX,
    FakeMt5Client,
    Mt5Rejected,
    Mt5Unreachable,
    WebApiMt5Client,
    amount_from_api,
    amount_to_api,
)


# ── 金額邊界 ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    "value,expected_micros",
    [
        (12.34, 12_340_000),
        (-5.0, -5_000_000),
        (0.1, 100_000),
        # float 加法的經典誤差，不處理就會變成 3300000.0000000003
        (1.1 + 2.2, 3_300_000),
        (0.1 + 0.2, 300_000),
        ("12.34", 12_340_000),
        (Decimal("12.34"), 12_340_000),
        (0, 0),
    ],
)
def test_amount_from_api(value, expected_micros):
    assert amount_from_api(value) == expected_micros


def test_amount_round_trip():
    micros = to_micros("1234.56")
    assert amount_from_api(float(amount_to_api(micros))) == micros


def test_amount_to_api_keeps_decimal():
    """送出端拿到的是 Decimal，不是 float —— 要不要降級由 serializer 決定。"""
    assert amount_to_api(12_340_000) == Decimal("12.34")
    assert isinstance(amount_to_api(1), Decimal)


# ── 自我設限 ─────────────────────────────────────────────────────────
# 我們持有整包 manager 權限，MT5 server 不會攔任何操作。限制只存在於這一層，
# 所以「不該有的方法」要用會失敗的測試釘住，而不是寫一句註解請人自律。
FORBIDDEN = [
    "user_add",
    "user_update",
    "user_delete",
    "add_user",
    "update_user",
    "delete_user",
    "user_password_change",
    "group_update",
]

ALLOWED = {"get_user", "get_account_balance_micros", "get_deals", "post_balance"}


@pytest.mark.parametrize("client_cls", [FakeMt5Client, WebApiMt5Client])
@pytest.mark.parametrize("name", FORBIDDEN)
def test_client_has_no_user_management(client_cls, name):
    """財務系統拿到能刪 MT5 用戶的權限，等於把「算錯一筆錢」升級成「刪掉一個客戶」。

    這條測試失敗代表有人把 user 管理的方法補上去了。那不是補完功能，是拆掉圍欄
    —— 要加之前請先讀 app/mt5/client.py 的模組 docstring。
    """
    assert not hasattr(client_cls, name), f"{client_cls.__name__} 不該有 {name}"


@pytest.mark.parametrize("client_cls", [FakeMt5Client, WebApiMt5Client])
def test_client_surface_is_exactly_four_methods(client_cls):
    public = {
        name
        for name in vars(client_cls)
        if not name.startswith("_") and callable(getattr(client_cls, name))
    }
    assert public == ALLOWED


def test_web_api_client_says_what_is_missing():
    """空殼要講清楚缺的是文件不是程式，否則下一個人會以為它壞了。"""
    client = WebApiMt5Client(base_url="https://mt5.example", login="1", password="x")
    with pytest.raises(NotImplementedError, match="Web API 文件"):
        client.post_balance(login="100001", amount_micros=1, kind="rebate", comment="FL-1-1")


# ── 假 client 的行為 ─────────────────────────────────────────────────
def test_comment_length_is_enforced():
    client = FakeMt5Client(balances={"100001": 0})
    with pytest.raises(Mt5Rejected, match=f"超過 {COMMENT_MAX}"):
        client.post_balance(
            login="100001", amount_micros=1, kind="rebate", comment="X" * (COMMENT_MAX + 1)
        )


def test_lost_response_still_moves_the_money():
    """這個假行為是整套設計的靶心：錢動了，我們卻收不到回音。"""
    client = FakeMt5Client(balances={"100001": 0}, lost_response_logins={"100001"})
    with pytest.raises(Mt5Unreachable):
        client.post_balance(login="100001", amount_micros=5_000_000, kind="rebate", comment="FL-1-1")

    assert client.balances["100001"] == 5_000_000
    # 而且查得到 —— 對帳就是靠這個把它找回來
    now = utcnow()
    deals = client.get_deals("100001", now - timedelta(minutes=1), now + timedelta(minutes=1))
    assert [d.comment for d in deals] == ["FL-1-1"]


def test_dead_login_moves_nothing():
    client = FakeMt5Client(balances={"100001": 0}, dead_logins={"100001"})
    with pytest.raises(Mt5Unreachable):
        client.post_balance(login="100001", amount_micros=5_000_000, kind="rebate", comment="FL-1-1")
    assert client.balances["100001"] == 0
    assert client.deals == []
