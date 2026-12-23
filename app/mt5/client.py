"""MT5 Web API 的 client，以及刻意不實作的那些操作。

我們持有整包 manager 權限，MT5 server 不會攔我們任何動作 —— 所以限制只能寫在
這一層。這個 client 只有四個方法，三讀一寫：

    get_user      讀　客戶基本資料（審核前驗證帳號存在）
    get_account   讀　當前 balance
    get_deals     讀　成交歷史（解除 in_doubt 的唯一手段）
    post_balance  寫　← 唯一的寫入

user_add / user_update / user_delete 刻意不包。財務系統拿到能刪 MT5 用戶的
權限，等於把「算錯一筆錢」的風險升級成「刪掉一個客戶」。這不是還沒做完，是
決定不做 —— tests/test_mt5_client.py 有一條測試會在有人把它補上去時失敗。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from typing import Any, Protocol

from app.models import utcnow
from app.money import from_micros, quantize_micros, to_micros

# MT5 deal 註記欄的長度上限。暫定 32 —— 實際值要以 Web API 文件為準，
# 這個常數就是之後唯一要改的地方。
COMMENT_MAX = 32


class Mt5Rejected(Exception):
    """MT5 明確拒絕了這筆操作（帳號不存在、群組不允許、金額超限……）。

    「明確」兩個字是重點：收到這個代表 MT5 收到了、處理了、並且回答「我沒做」。
    所以可以安全地標成 failed，也可以安全地重送。
    """


class Mt5Unreachable(Exception):
    """送出後沒能確認結果：timeout、連線中斷、回應解析不了。

    這不是失敗。操作**可能已經在 MT5 生效了**，我們只是沒收到回音。收到這個
    一律進 in_doubt，絕不重送、絕不標 failed —— 重送就是重複入帳。
    """


@dataclass(frozen=True)
class BalanceResult:
    deal_ticket: str
    # 從 MT5 回讀的實際金額，給呼叫端跟送出值比對用
    confirmed_amount_micros: int


@dataclass(frozen=True)
class DealRecord:
    ticket: str
    login: str
    amount_micros: int
    comment: str
    at: datetime


def amount_to_api(micros: int) -> Decimal:
    """micros → Decimal。要不要再轉成 float/str 由實際的 serializer 決定。"""
    return from_micros(micros)


def amount_from_api(value: object) -> int:
    """Web API 回來的金額 → micros。

    JSON number 進到 Python 就是 float，不能直接丟給 money.to_micros —— 它會
    擋掉 float，而且擋得對。先 str() 再 Decimal 才不會把 0.1 變成
    0.1000000000000000055511151231257827。

    這裡用 quantize_micros（會進位）而不是 to_micros（超過 6 位小數就報錯）是
    安全的：呼叫端一定會拿結果去跟送出的金額比對，真的對不上仍然會被擋下來。
    """
    if isinstance(value, float):
        return quantize_micros(Decimal(str(value)))
    return to_micros(value)


class Mt5Client(Protocol):
    """能做什麼就只有這些。要加方法前先讀本模組的 docstring。"""

    def get_user(self, login: str) -> dict[str, Any] | None: ...

    def get_account_balance_micros(self, login: str) -> int: ...

    def get_deals(self, login: str, since: datetime, until: datetime) -> list[DealRecord]: ...

    def post_balance(
        self, *, login: str, amount_micros: int, kind: str, comment: str
    ) -> BalanceResult: ...


@dataclass
class FakeMt5Client:
    """開發與測試用。真錢不可能拿來測。

    三個行為開關對應三種真實世界的狀況：

      reject_logins          MT5 明確拒絕 → Mt5Rejected
      lost_response_logins   送出成功但回應掉了 → 記下 deal 再丟 Mt5Unreachable
      dead_logins            根本沒送到 → 不記 deal 就丟 Mt5Unreachable

    中間那個是整套設計最該被測到的情境：MT5 那邊錢已經動了，我們卻不知道。
    對帳程序必須靠 get_deals 把它找回來，而不是把它當失敗重送。
    """

    balances: dict[str, int] = field(default_factory=dict)
    reject_logins: set[str] = field(default_factory=set)
    lost_response_logins: set[str] = field(default_factory=set)
    dead_logins: set[str] = field(default_factory=set)

    deals: list[DealRecord] = field(default_factory=list)
    _next_ticket: int = 50_000_000

    def get_user(self, login: str) -> dict[str, Any] | None:
        if login not in self.balances:
            return None
        return {"login": login, "group": "real\\standard"}

    def get_account_balance_micros(self, login: str) -> int:
        if login not in self.balances:
            raise Mt5Rejected(f"帳號 {login} 不存在")
        return self.balances[login]

    def get_deals(self, login: str, since: datetime, until: datetime) -> list[DealRecord]:
        return [d for d in self.deals if d.login == login and since <= d.at <= until]

    def post_balance(
        self, *, login: str, amount_micros: int, kind: str, comment: str
    ) -> BalanceResult:
        if len(comment) > COMMENT_MAX:
            raise Mt5Rejected(f"註記超過 {COMMENT_MAX} 字元：{comment!r}")
        if login in self.reject_logins:
            raise Mt5Rejected(f"帳號 {login} 的群組不允許 balance operation")
        if login in self.dead_logins:
            raise Mt5Unreachable(f"連線中斷，{login} 這筆沒有送達")

        deal = self._apply(login, amount_micros, comment)
        if login in self.lost_response_logins:
            # 錢動了，但我們收不到回音 —— in_doubt 的原型
            raise Mt5Unreachable(f"{login} 這筆已送出但沒收到回應")
        return BalanceResult(
            deal_ticket=deal.ticket, confirmed_amount_micros=deal.amount_micros
        )

    def _apply(self, login: str, amount_micros: int, comment: str) -> DealRecord:
        self._next_ticket += 1
        self.balances[login] = self.balances.get(login, 0) + amount_micros
        deal = DealRecord(
            ticket=str(self._next_ticket),
            login=login,
            amount_micros=amount_micros,
            comment=comment,
            at=utcnow(),
        )
        self.deals.append(deal)
        return deal


class WebApiMt5Client:
    """真正打 MT5 Web API 的實作。**目前是空殼。**

    缺的不是程式而是規格：Web API 文件只發給 broker，認證的 challenge-response
    步驟（auth_start → srv_rand → hash → auth_answer）、各 endpoint 的實際欄位
    名、COMMENT_MAX 的真實上限，都必須照那份文件才寫得出來，猜不得 —— 猜錯的
    後果是錢進錯帳號。

    拿到文件後要補的就是下面幾個方法，介面維持 Mt5Client 不變，service 一行
    都不用改。
    """

    def __init__(self, *, base_url: str, login: str, password: str) -> None:
        self.base_url = base_url
        self.login = login
        self._password = password

    def _not_yet(self, what: str) -> None:
        raise NotImplementedError(
            f"{what} 還沒有實作：需要 MetaQuotes 的 MT5 Web API 文件才能確定"
            "認證步驟與欄位格式。目前請用 FakeMt5Client 測流程。"
        )

    def get_user(self, login: str) -> dict[str, Any] | None:
        self._not_yet("get_user")

    def get_account_balance_micros(self, login: str) -> int:
        self._not_yet("get_account_balance_micros")

    def get_deals(self, login: str, since: datetime, until: datetime) -> list[DealRecord]:
        self._not_yet("get_deals")

    def post_balance(
        self, *, login: str, amount_micros: int, kind: str, comment: str
    ) -> BalanceResult:
        self._not_yet("post_balance")
