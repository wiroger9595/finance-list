"""人工建檔：新簽約在 Eda 的總表帶到之前，先把合約建進系統。

為什麼需要它：客戶這週簽的約，總表下週才會帶到，中間這一期的紅利與業績 3%
算不出來。先建起來，下次重匯時這張合約會以 CONFLICT 出現在對照頁，由審核
主管決定要不要讓檔案的值蓋過去 —— 衝突那一套不必為人工建檔另開特例。

**能改的只有「沒有任何批次背書」的合約**（Contract.is_manual）。一旦被某份
總表覆蓋過，它就是對過帳的資料，再手改會讓畫面上的值說不出自己是哪來的。

型別轉換借 importing/mapper 的 apply_transform：人在表單填的「2026-12-30」
跟 Eda 檔案裡的那一格要變成同一個東西，兩套解析遲早會在某個格式上分岔。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import record_action
from app.contracts import MANUAL_ENTRY_FIELDS
from app.importing.mapper import MappingError, apply_transform
from app.models import Client, Contract
from app.money import from_micros

# 表單上每一欄叫什麼、怎麼解析。鍵就是 contract 的欄名 —— 跟 normalized 的
# key 一樣，所以 MANUAL_ENTRY_FIELDS 可以直接拿來跑迴圈。
#
# 匯率與係數用 decimal 不用 decimal_text：decimal_text 的寬容是為了總表列 86
# 的 'HKD7.83651'（Eda 標記「這列要人工指定匯率」的寫法）。人在表單填的沒有
# 這個理由，填不成數字就當場講，不要放進去等週報表把它擋下來。
FIELDS: dict[str, tuple[str, str]] = {
    "buy_account": ("買入帳號", "account_no"),
    "trade_date": ("進場日期", "date"),
    "sell_account": ("賣出帳號", "account_no"),
    "client_name": ("姓名", "text"),
    "amount_usd": ("金額（US$）", "money"),
    "fx_rate": ("匯率", "decimal"),
    "bonus_day_of_month": ("紅利日號數", "int"),
    "bonus_status": ("狀態", "text"),
    "rate_coefficient": ("係數", "decimal"),
    "bonus_days": ("天數", "int"),
    "receipt_note": ("領取方式", "text"),
    "doc_no": ("合約帳號", "text"),
    "remark": ("備註", "text"),
}


class ContractRejected(Exception):
    """這次建檔／修改不被允許。由路由轉成 flash 訊息。"""


def label(field: str) -> str:
    return FIELDS[field][0]


def _parse(field: str, raw: Any) -> Any:
    name, transform = FIELDS[field]
    try:
        return apply_transform(raw, transform, name)
    except MappingError as exc:
        raise ContractRejected(f"{name}：{exc.reason}") from exc


def parse_form(raw: Mapping[str, Any]) -> dict[str, Any]:
    """表單欄位 → 正規化的值。只處理 MANUAL_ENTRY_FIELDS，身分欄另外收。

    空白一律是 None 而不是跳過：編輯表單送出的是完整狀態，使用者把某一格清空
    就是要把它清掉。

    client_name 不在這裡解析 —— 它由 parse_client 從客戶主檔查出來（表單送的
    是 client_code）。留在這裡的話，表單沒送 client_name 就會被解析成 None，
    編輯一次就把姓名清掉了。
    """
    values = {
        f: _parse(f, raw.get(f)) for f in MANUAL_ENTRY_FIELDS if f != "client_name"
    }

    day = values.get("bonus_day_of_month")
    if day is not None and not 1 <= day <= 31:
        raise ContractRejected("紅利日號數要在 1 到 31 之間。")
    # 來源檔那一格裡這兩件事不會同時出現（mapper 的 bonus_day 回的是「號數或
    # 狀態」），表單也不該造得出來 —— 那種合約匯入永遠產不出來，之後拿它跟
    # 總表對帳會對不起來
    if day is not None and values.get("bonus_status"):
        raise ContractRejected(
            "紅利日號數與狀態只能填一個：有號數就會按月發，填了狀態表示不發。"
        )

    days = values.get("bonus_days")
    if days is not None and days <= 0:
        raise ContractRejected("天數要大於 0。")
    return values


def parse_client(session: Session, raw: Mapping[str, Any]) -> tuple[str, str]:
    """表單送回來的客戶編號 → (編號, 客戶當下的姓名)。

    姓名不從表單收：下拉送的是編號，名字由這裡從主檔查出來寫進 client_name。
    讓前端送名字的話，兩位同名客戶送回來的字串一模一樣，而且使用者改了 HTML
    就能塞任意字串進去 —— 姓名只能是主檔上真的有的那個。
    """
    code = (raw.get("client_code") or "").strip()
    if not code:
        raise ContractRejected("請選擇客戶。名單裡沒有這個人的話，要先去客戶名單新增。")

    client = session.scalar(select(Client).where(Client.code == code))
    if client is None:
        raise ContractRejected(f"找不到編號 {code} 的客戶，請重新選擇。")
    return client.code, client.name


def parse_identity(raw: Mapping[str, Any]) -> tuple[str, date]:
    """合約身分。兩欄都必填 —— 缺任一個這張合約就無法識別。"""
    account = _parse("buy_account", raw.get("buy_account"))
    if not account:
        raise ContractRejected("買入帳號不能空白。")
    trade_date = _parse("trade_date", raw.get("trade_date"))
    if not trade_date:
        raise ContractRejected("進場日期不能空白。")
    # mapper 的 date transform 回 ISO 字串，Date 欄位只收 date 物件
    return str(account), date.fromisoformat(trade_date)


def create_contract(
    session: Session,
    *,
    buy_account: str,
    trade_date: date,
    values: dict[str, Any],
    actor: str,
) -> Contract:
    """建一張合約。first_seen_batch_id 留空 —— 它就是「手動」的全部意思。"""
    existing = session.scalar(
        select(Contract).where(
            Contract.buy_account == buy_account, Contract.trade_date == trade_date
        )
    )
    if existing is not None:
        raise ContractRejected(
            f"{buy_account} 在 {trade_date} 這天的合約已經存在了"
            "（一張合約的身分就是「買入帳號 + 進場日期」）。"
        )

    contract = Contract(buy_account=buy_account, trade_date=trade_date, **values)
    session.add(contract)
    session.flush()
    record_action(
        session,
        actor=actor,
        action="contract.created",
        object_type="contract",
        object_id=f"{buy_account}@{trade_date.isoformat()}",
        # 記值不只記欄名：日後要回答「當初是誰照什麼數字建的」，只有欄名答不了
        detail={"values": {f: _loggable(v) for f, v in values.items() if v is not None}},
    )
    return contract


def update_contract(
    session: Session, contract: Contract, values: dict[str, Any], *, actor: str
) -> Contract:
    """改一張手動建的合約。

    護欄寫在這裡不寫在路由：模板不畫編輯連結只是體貼，真正不能發生的事要擋在
    每個呼叫端都會經過的地方（跟 app/users.py 同一個理由）。
    """
    if not contract.is_manual:
        raise ContractRejected(
            "這張合約的資料來自匯入的檔案，不能手動修改。"
            "要改匯率或係數請用人工指定欄位，其餘欄位請重新匯入並勾選覆蓋。"
        )

    # 只比 values 真的帶了的欄位：client_name / client_code 由 parse_client 供應，
    # 不一定出現在這份 dict 裡，用 MANUAL_ENTRY_FIELDS 硬跑會 KeyError
    differences = {
        f: (getattr(contract, f), v) for f, v in values.items() if getattr(contract, f) != v
    }
    if not differences:
        return contract

    for field, value in values.items():
        setattr(contract, field, value)
    record_action(
        session,
        actor=actor,
        action="contract.updated",
        object_type="contract",
        object_id=f"{contract.buy_account}@{contract.trade_date.isoformat()}",
        detail={
            "differences": {
                f: [_loggable(old), _loggable(new)] for f, (old, new) in differences.items()
            }
        },
    )
    return contract


def _loggable(value: Any) -> Any:
    """AuditLog.detail 是 JSON 欄位，date 進不去。"""
    return value.isoformat() if isinstance(value, date) else value


def form_values(contract: Contract | None) -> dict[str, Any]:
    """表單要預填的值。新增時是空的。

    金額在 DB 裡是 micro-USD，回到輸入框要還原成人填的那個數字 —— 不還原的話
    編輯一次就會變成一百萬倍。
    """
    if contract is None:
        return {}

    values: dict[str, Any] = {
        "buy_account": contract.buy_account,
        "trade_date": contract.trade_date,
        "client_code": contract.client_code,
    }
    for field in MANUAL_ENTRY_FIELDS:
        value = getattr(contract, field)
        values[field] = (
            from_micros(value) if field == "amount_usd" and value is not None else value
        )
    return values
