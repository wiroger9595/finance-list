"""客戶名單與建檔。

看名單四個角色都可以（跟總表同一個權限），新增與修改沿用 contract.edit ——
建客戶跟建合約是同一件事的兩半，拆成兩個權限只會讓「財務可以建合約但建不了
客戶」這種組合跑出來。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import clients
from app.auth import DbSession, require_perm
from app.clients import ClientRejected
from app.models import Client, User
from app.web import flash, render

router = APIRouter(prefix="/clients")

Viewer = Annotated[User, Depends(require_perm("data.view"))]
Editor = Annotated[User, Depends(require_perm("contract.edit"))]


def _back() -> RedirectResponse:
    return RedirectResponse("/clients", status_code=303)


@router.get("")
async def list_page(request: Request, session: DbSession, user: Viewer):
    stats = clients.contract_stats(session)
    everyone = clients.list_clients(session)
    # 哪些名字不只一個人。同名本身是允許的（身分是 id），但畫面要標出來 ——
    # 否則名單上兩列一模一樣，看的人會以為是重複資料而去刪掉其中一個
    seen: dict[str, int] = {}
    for c in everyone:
        seen[c.name] = seen.get(c.name, 0) + 1
    rows = [
        {"client": c, "stats": stats.get(c.code, {}), "dup": seen[c.name] > 1}
        for c in everyone
    ]
    return render(request, "clients/list.html", {"rows": rows, "user": user})


@router.get("/new")
async def new_page(request: Request, user: Editor):
    return render(request, "clients/form.html", {"client": None, "values": {}, "user": user})


@router.post("")
async def create(
    request: Request,
    session: DbSession,
    user: Editor,
    name: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
):
    # 建立前先數同名的有幾位：同名是允許的（身分是編號），但使用者多半是
    # 不小心建重複，而不是真的有兩位同名客戶 —— 要當場講，不是讓他事後才發現
    same_name = clients.count_by_name(session, name)
    try:
        client = clients.create_client(session, name=name, note=note, actor=user.username)
        session.commit()
    except ClientRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return render(
            request,
            "clients/form.html",
            {"client": None, "values": {"name": name, "note": note}, "user": user},
        )

    if same_name:
        flash(
            request,
            f"已新增「{client.name}」，編號 {client.code}。"
            f"注意：名單裡本來就有 {same_name} 位同名的人 —— "
            f"如果這是重複建立，請把這一筆改掉或刪掉。",
            "info",
        )
    else:
        flash(
            request,
            f"已把「{client.name}」加進客戶名單（編號 {client.code}），建合約時就選得到了。",
            "success",
        )
    return _back()


@router.get("/{client_id}/edit")
async def edit_page(request: Request, session: DbSession, user: Editor, client_id: int):
    client = session.get(Client, client_id)
    if client is None:
        flash(request, "找不到這位客戶。", "error")
        return _back()
    return render(
        request,
        "clients/form.html",
        {"client": client, "values": {"name": client.name, "note": client.note}, "user": user},
    )


@router.post("/{client_id}/edit")
async def save(
    request: Request,
    session: DbSession,
    user: Editor,
    client_id: int,
    name: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
):
    client = session.get(Client, client_id)
    if client is None:
        flash(request, "找不到這位客戶。", "error")
        return _back()

    old_name = client.name
    try:
        _, renamed = clients.update_client(
            session, client, name=name, note=note, actor=user.username
        )
        session.commit()
    except ClientRejected as exc:
        session.rollback()
        flash(request, str(exc), "error")
        return render(
            request,
            "clients/form.html",
            {"client": client, "values": {"name": name, "note": note}, "user": user},
        )

    if client.name != old_name:
        # 連帶改了幾張一定要講：這是一次會動到既有資料的改名，使用者要能當場
        # 核對張數對不對，而不是事後翻稽核
        flash(
            request,
            f"「{old_name}」已改名為「{client.name}」，"
            f"{renamed} 張既有合約上的姓名一起改掉了。",
            "success",
        )
    else:
        flash(request, f"「{client.name}」已更新。", "success")
    return _back()
