"""寄信。

目前沒有接真實的寄信服務，預設實作只把信寫進 log。這樣重設密碼的流程可以
整條做完、測完，之後拿到金鑰只要多一個 class，呼叫端一行都不用改。

為什麼是介面而不是直接寫死 smtplib：PaaS 對 outbound SMTP port 的限制很常見，
真的要上線時走 HTTP API 的服務機會更大，那跟 SMTP 是完全不同的呼叫方式。
"""

from __future__ import annotations

import logging
from typing import Protocol

from app.config import get_settings

logger = logging.getLogger("app.mailer")


class MailFailed(Exception):
    """信沒寄出去。呼叫端要讓使用者知道，不能假裝寄成功了。"""


class Mailer(Protocol):
    def send(self, *, to: str, subject: str, body: str) -> None: ...


class LogMailer:
    """只寫 log。預設實作。

    刻意把整封信印出來：本機開發時要能直接把連結複製起來點開，否則整條
    流程在接上真實寄信之前都沒辦法手動驗。
    """

    def send(self, *, to: str, subject: str, body: str) -> None:
        logger.info(
            "[mail] to=%s from=%s subject=%s\n%s",
            to,
            get_settings().mail_from,
            subject,
            body,
        )


def get_mailer() -> Mailer:
    """FastAPI dependency。測試用 dependency_overrides 換成假的。"""
    backend = get_settings().mail_backend
    if backend == "log":
        return LogMailer()
    # 寧可在啟動時炸掉，也不要默默退回 log —— 那會變成「以為寄了其實沒寄」
    raise MailFailed(f"不認得的 FL_MAIL_BACKEND：{backend}")


def mask(address: str) -> str:
    """r***@bksmarkets.com。回報「已寄到哪」時用，不把完整信箱印在畫面上。"""
    name, _, domain = address.partition("@")
    if not domain:
        return "***"
    return f"{name[:1]}***@{domain}"


def welcome_email(display_name: str, url: str, hours: int) -> tuple[str, str]:
    return (
        "Finance List：設定你的密碼",
        f"""{display_name} 你好，

有人在 Finance List 幫你開了帳號。請點下面的連結設定你自己的密碼：

{url}

這條連結 {hours} 小時內有效，而且只能用一次。
開帳號的人不會知道你設了什麼密碼。

如果你不知道這是什麼，請直接回報，不要點連結。
""",
    )


def reset_email(display_name: str, url: str, hours: int) -> tuple[str, str]:
    return (
        "Finance List：重新設定密碼",
        f"""{display_name} 你好，

有人幫你的 Finance List 帳號要了一條重設密碼的連結：

{url}

這條連結 {hours} 小時內有效，而且只能用一次。設定完成後舊的登入狀態會全部失效。

如果這不是你要求的，請立刻回報 —— 在你設定新密碼之前，你原本的密碼仍然有效。
""",
    )
