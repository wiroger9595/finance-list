"""客戶主檔：新增、改名、改備註。

跟 app/users.py 同一個形狀：護欄寫在這裡不寫在模板，模板不畫按鈕只是體貼，
真正不能發生的事要擋在每個呼叫端都會經過的地方。

名單上的合約張數與金額是從 contract 算出來的（用 client_code 分組），不是
存在客戶身上的欄位 —— 存一份就要維護一份，而它每次匯入都會變。
"""

from __future__ import annotations

import secrets
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.audit import record_action
from app.models import Client, Contract

MAX_NAME = 128

# 客戶編號：對外講得出口的識別碼。BKS-A3F9K2
#
# 為什麼不直接用 id：自增主鍵寫在單據上等於告訴對方「我們總共有幾個客戶」，
# 而且下一號是什麼人人都猜得到。
#
# 字元集去掉 0 O 1 I L U —— 編號會被電話報出去、手抄到單據上，這幾個字是
# 抄錯的大宗。U 一併拿掉是因為手寫時跟 V 難分。
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_PREFIX = "BKS"
CODE_LENGTH = 6
# 碰撞重試幾次就放棄。30^6 ≈ 7.3 億組，105 位客戶撞不到；真的連撞五次表示
# 不是運氣問題（例如亂數源壞了），那要當場炸掉而不是繼續發重複的號
_CODE_ATTEMPTS = 5


class ClientRejected(Exception):
    """這次客戶動作不被允許。由路由轉成 flash 訊息。"""


def generate_code(session: Session) -> str:
    """發一組沒人用過的客戶編號。

    用 secrets 不用 random：random 是可預測的偽亂數，知道幾組編號就能推出
    下一組 —— 編號會出現在對外單據上，不該是猜得到的。

    唯一性最終由 DB 的唯一約束保證，這裡的查詢只是讓使用者看到友善訊息而不是
    IntegrityError。
    """
    for _ in range(_CODE_ATTEMPTS):
        body = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        code = f"{CODE_PREFIX}-{body}"
        if session.scalar(select(Client).where(Client.code == code)) is None:
            return code
    raise ClientRejected("產不出不重複的客戶編號，請再試一次。")


def _clean(name: str) -> str:
    """前後空白去掉。

    「王小明」與「王小明 」在唯一約束眼裡是兩位客戶，但在人眼裡不是 ——
    這正是把客戶抽成主檔要解決的問題，不能從自己這裡漏進來。
    """
    return (name or "").strip()


def count_by_name(session: Session, name: str) -> int:
    """名單裡已經有幾位叫這個名字。

    同名不擋（身分是編號），但要讓使用者知道 —— 絕大多數的同名是手滑建重複，
    不是真的來了第二位王小明。
    """
    return session.scalar(
        select(func.count()).select_from(Client).where(Client.name == _clean(name))
    ) or 0


def codes_by_name(session: Session, names: Iterable[str]) -> dict[str, str]:
    """姓名 → 客戶編號，只收**唯一對得到**的那些。

    匯入靠它把合約關到客戶：來源檔只有姓名，而姓名後面那個尾碼（客戶BA／
    客戶BA2／客戶BA5）就是為了不重複才加的，對得到唯一一位時關上去是安全的。

    同名的一律不收。沒有人能決定是哪一位，猜一個關上去比留空白糟 —— 留空白
    在畫面上會標「未關聯」等人處理，關錯了不會有任何人發現。

    整批查一次：Turso 每個 statement 一次網路往返，逐列查 500 列就是 500 次。
    """
    wanted = {_clean(n) for n in names if _clean(n)}
    if not wanted:
        return {}
    found: dict[str, str | None] = {}
    for c in session.scalars(select(Client).where(Client.name.in_(wanted))):
        # 第二次遇到同一個名字就把它打掉，不是留第一位
        found[c.name] = None if c.name in found else c.code
    return {name: code for name, code in found.items() if code is not None}


def list_clients(session: Session) -> list[Client]:
    return list(session.scalars(select(Client).order_by(Client.name)))


def options(session: Session) -> list[tuple[str, str]]:
    """建合約時下拉可以選的客戶：(編號, 顯示文字)。

    值是編號不是名字 —— 兩位「王小明」在下拉上長得一模一樣，送回來的若是
    名字，後端永遠不知道使用者選的是哪一位。

    同名的人後面補上編號與備註，否則畫面上兩列字一樣，選的人也分不出來。
    """
    rows = list(session.scalars(select(Client).order_by(Client.name, Client.id)))
    seen: dict[str, int] = {}
    for c in rows:
        seen[c.name] = seen.get(c.name, 0) + 1
    out: list[tuple[int, str]] = []
    for c in rows:
        label = c.name
        if seen[c.name] > 1:
            # 同名時把編號補上去 —— 兩列一模一樣的話，選的人分不出是哪一位
            label = f"{c.name}（{c.code}{'・' + c.note if c.note else ''}）"
        out.append((c.code, label))
    return out


def contract_stats(session: Session) -> dict[str, dict[str, Any]]:
    """每位客戶有幾張合約、金額合計多少、最早最晚進場日。鍵是客戶編號。

    用 client_code 分組而不是姓名：同名的兩位客戶用姓名分組會被併成一列，
    而那正是這套關聯要避免的事。

    一次 GROUP BY 撈回來，不要逐位客戶查（Turso 每個 statement 一次網路往返，
    105 位就是 105 次）。

    金額只加總 US$：每張合約的匯率可能不同，換成台幣再相加是把不同匯率的錢
    混在一起，那個數字沒有意義。
    """
    rows = session.execute(
        select(
            Contract.client_code,
            func.count().label("contracts"),
            # 人工指定優先，與統計頁的 stats.inflow_usd 同一條規則 —— 兩邊
            # 不一致的話，客戶頁的合計與統計頁的入金會差一筆而且沒有人說得出為什麼
            func.sum(
                func.coalesce(Contract.override_amount_usd, Contract.amount_usd)
            ).label("amount"),
            func.min(Contract.trade_date).label("first"),
            func.max(Contract.trade_date).label("last"),
        )
        .where(Contract.client_code.is_not(None))
        .group_by(Contract.client_code)
    ).all()
    return {
        r.client_code: {
            "contracts": r.contracts,
            "amount": r.amount,
            "first": r.first,
            "last": r.last,
        }
        for r in rows
    }


def create_client(session: Session, *, name: str, note: str | None, actor: str) -> Client:
    name = _clean(name)
    if not name:
        raise ClientRejected("客戶姓名不能空白。")
    if len(name) > MAX_NAME:
        raise ClientRejected(f"客戶姓名最多 {MAX_NAME} 個字。")
    # 同名不擋 —— 兩位「王小明」是會發生的事，身分是 id 不是姓名。
    # 呼叫端負責提醒「名單裡已經有同名的人」，決定權留給使用者。

    client = Client(
        name=name, note=(note or "").strip() or None, code=generate_code(session)
    )
    session.add(client)
    session.flush()
    record_action(
        session,
        actor=actor,
        action="client.created",
        object_type="client",
        object_id=str(client.id),
        detail={"name": name, "code": client.code},
    )
    return client


def update_client(
    session: Session, client: Client, *, name: str, note: str | None, actor: str
) -> tuple[Client, int]:
    """改名字或備註。回傳 (客戶, 連帶改掉的合約張數)。

    改名會把既有合約上的 client_name 一起換掉。不連動的話，改完名字這位客戶
    的合約張數會變成 0，舊合約留在一個名單上已經不存在的名字底下 —— 而畫面
    不會給任何線索。

    一個 UPDATE 做完，不逐列改（Turso 每個 statement 一次網路往返）。
    """
    name = _clean(name)
    if not name:
        raise ClientRejected("客戶姓名不能空白。")
    if len(name) > MAX_NAME:
        raise ClientRejected(f"客戶姓名最多 {MAX_NAME} 個字。")

    note = (note or "").strip() or None
    old_name = client.name
    changes: dict[str, list] = {}
    if old_name != name:
        changes["name"] = [old_name, name]
    if client.note != note:
        changes["note"] = [client.note, note]
    if not changes:
        return client, 0

    renamed = 0
    if "name" in changes:
        # 關聯是 client_code，所以合約本來就會跟著顯示新名字（Contract
        # .display_client）—— 這裡改的是 client_name 那份「檔案原文」，讓匯出
        # 與篩選跟畫面一致。
        #
        # 只改掛在這位客戶身上的合約（用編號當條件，不是用舊名字）：
        # 名單裡另一位同名的人，他的合約不該被這次改名掃到。
        renamed = session.execute(
            update(Contract)
            .where(Contract.client_code == client.code)
            .values(client_name=name)
        ).rowcount

    client.name, client.note = name, note
    record_action(
        session,
        actor=actor,
        action="client.updated",
        object_type="client",
        object_id=str(client.id),
        # 連帶改了幾張合約要記下來：改名之後舊名字在系統裡一筆都不剩，
        # 稽核是唯一能回答「那些合約本來叫什麼」的地方
        detail={"changes": changes, "contracts_renamed": renamed},
    )
    return client, renamed
