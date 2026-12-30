"""人工建檔的四個端點。只有能寫合約的角色進得來。

整個 router 掛同一個權限，所以不會有「新增端點忘了擋」的縫（跟 routes/users.py
同一個理由）。

路徑刻意避開 data.py 既有的 /contracts 與 /contracts/export：建立走兩段的
POST /contracts（data.py 沒有這個端點），修改走三段的 /{id}/edit。用
POST /contracts/{id} 的話，萬一哪天有人調換 main.py 的 include_router 順序，
/contracts/export 會先撞上 {contract_id:int} 的型別轉換而變成 422 —— 匯出
就這樣壞掉，而錯誤訊息完全不會提到順序。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse

from app import clients as client_master
from app import contract_entry
from app.auth import DbSession, require_perm
from app.contract_entry import ContractRejected
from app.contracts import MANUAL_ENTRY_FIELDS
from app.models import Contract, User
from app.web import flash, render

router = APIRouter(
    prefix="/contracts",
    dependencies=[Depends(require_perm("contract.edit"))],
)

EditorUser = Annotated[User, Depends(require_perm("contract.edit"))]


def _back() -> RedirectResponse:
    return RedirectResponse("/contracts", status_code=303)


def _form_page(
    request: Request, session, user: User, *, contract: Contract | None, values: dict
):
    """新增與編輯共用同一份模板，contract 是 None 就是新增。"""
    return render(
        request,
        "data/contract_form.html",
        {
            "contract": contract,
            "values": values,
            "fields": MANUAL_ENTRY_FIELDS,
            "labels": contract_entry.FIELDS,
            # 選項來自客戶主檔，不是從既有合約撈 distinct —— 名單才是真相來源
            "client_options": client_master.options(session),
            "user": user,
        },
    )


@router.get("/new")
async def new_contract(request: Request, session: DbSession, user: EditorUser):
    return _form_page(request, session, user, contract=None, values={})


@router.post("")
async def create_contract(request: Request, session: DbSession, user: EditorUser):
    form = await request.form()
    try:
        buy_account, trade_date = contract_entry.parse_identity(form)
        values = contract_entry.parse_form(form)
        # 姓名由主檔查出來，不從表單收（見 contract_entry.parse_client）
        values["client_code"], values["client_name"] = contract_entry.parse_client(session, form)
        contract = contract_entry.create_contract(
            session,
            buy_account=buy_account,
            trade_date=trade_date,
            values=values,
            actor=user.username,
        )
        session.commit()
    except ContractRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        # 不 redirect：13 個欄位填到一半被退回空白表單，比錯誤本身更氣人
        return _form_page(request, session, user, contract=None, values=dict(form))

    flash(
        request,
        f"已建立 {contract.buy_account}（{contract.trade_date}）的合約。"
        "下次匯入總表帶到這張合約時，它會以衝突出現在對照頁。",
        "success",
    )
    return _back()


@router.get("/{contract_id}/edit")
async def edit_contract(request: Request, session: DbSession, user: EditorUser, contract_id: int):
    contract = session.get(Contract, contract_id)
    if contract is None:
        flash(request, "找不到這張合約。", "error")
        return _back()
    if not contract.is_manual:
        flash(request, "這張合約的資料來自匯入的檔案，不能手動修改。", "error")
        return _back()
    return _form_page(
        request, session, user, contract=contract,
        values=contract_entry.form_values(contract),
    )


@router.post("/{contract_id}/edit")
async def save_contract(request: Request, session: DbSession, user: EditorUser, contract_id: int):
    contract = session.get(Contract, contract_id)
    if contract is None:
        flash(request, "找不到這張合約。", "error")
        return _back()

    form = await request.form()
    try:
        values = contract_entry.parse_form(form)
        values["client_code"], values["client_name"] = contract_entry.parse_client(session, form)
        contract_entry.update_contract(session, contract, values, actor=user.username)
        session.commit()
    except ContractRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return _form_page(request, session, user, contract=contract, values=dict(form))

    flash(request, f"{contract.buy_account}（{contract.trade_date}）的合約已更新。", "success")
    return _back()
