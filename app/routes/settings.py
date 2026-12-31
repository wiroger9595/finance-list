"""欄位顯示設定。只有系統管理與財務操作（會計）進得來。

整個 router 掛同一個權限，所以不會有「新增端點忘了擋」的縫 —— 與 /users
那邊同一套寫法。

這份設定不是個人偏好：改完所有人的總表、週表與總表匯出檔都跟著變。放在獨立
一頁而不是篩選列旁邊，就是為了讓它看起來像設定、不像「我自己的檢視」。
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from app import table_columns as cols
from app.audit import record_action
from app.auth import DbSession, require_perm
from app.models import User
from app.web import flash, render

router = APIRouter(
    prefix="/settings",
    dependencies=[Depends(require_perm("column.manage"))],
)

ColumnManager = Annotated[User, Depends(require_perm("column.manage"))]


def _back() -> RedirectResponse:
    return RedirectResponse("/settings/columns", status_code=303)


# 「人工指定」匯出三欄，欄名又長又重複（人工指定匯率／係數／原因），寫在
# 欄位名旁邊會把那一格的標題擠成兩行、勾選框跟著縮掉。那三欄在匯出檔的
# 標題列上看得到，設定頁不必再列一次。
_NO_NOTE = frozenset({"overrides"})


def _note(column) -> str:
    """欄位名後面那行小字。空字串代表這一格不印。"""
    if column.key in _NO_NOTE:
        return ""
    if not column.exports:
        return "畫面限定"
    # 畫面上一格、匯出檔裡好幾欄的那些要寫出來：關掉「匯率」連係數一起不見，
    # 不講的話會以為只少了看得到的那一格
    if len(column.exports) > 1:
        return "匯出：" + "、".join(label for _, label in column.exports)
    return ""


@router.get("/columns")
async def edit_columns(request: Request, session: DbSession, user: ColumnManager):
    hidden = cols.hidden_map(session, cols.TABLES)
    return render(
        request,
        "settings/columns.html",
        {
            # 勾起來的是「要顯示的」，存下來的是「藏起來的」—— 勾選框問的是
            # 「要不要印」，反過來問一次沒有人想得清楚
            "tables": [
                {
                    "key": table,
                    "name": cols.TABLE_NAMES[table],
                    "columns": [
                        {"key": c.key, "label": c.label,
                         "shown": c.key not in hidden[table],
                         "note": _note(c)}
                        for c in cols.all_columns(table)
                    ],
                }
                for table in cols.TABLES
            ],
            "user": user,
        },
    )


@router.post("/columns")
async def save_columns(
    request: Request,
    session: DbSession,
    user: ColumnManager,
    # 一頁一張 form，三張表一起送上來。一欄都沒勾的表在 show 裡完全不會出現，
    # 所以要靠 table 認出它有被送出來 —— 不然「整張關掉」會被當成「沒送這張
    # 表」而靜靜留著舊設定
    table: Annotated[list[str], Form()] = [],  # noqa: B006 —— FastAPI 的表單預設值
    show: Annotated[list[str], Form()] = [],  # noqa: B006 —— 同上
):
    unknown = [t for t in table if t not in cols.TABLES]
    if unknown:
        flash(request, f"沒有「{unknown[0]}」這張表。", "error")
        return _back()

    # 勾選框送的是「表:欄位」：三張表的欄位名會重複（兩邊都有 subtotal），
    # 不帶表名的話一張表的勾選會算到另一張頭上
    chosen: dict[str, set[str]] = {t: set() for t in table}
    for value in show:
        table_key, _, column_key = value.partition(":")
        if table_key in chosen:
            chosen[table_key].add(column_key)

    hidden = {
        t: {c.key for c in cols.all_columns(t) if c.key not in keys}
        for t, keys in chosen.items()
    }
    # 一欄都不留的話畫面上只剩表頭，而看到的人分不出那是設定造成的還是沒資料。
    # 有一張不合格就整批不存：存一半的話，哪幾張進去了只能自己回頭一張張看
    empty = [t for t, keys in hidden.items() if not cols.screen_columns(t, keys)]
    if empty:
        flash(request, f"{cols.TABLE_NAMES[empty[0]]}至少要留一欄。", "error")
        return _back()

    before = cols.hidden_map(session, hidden)
    changed = [t for t, keys in hidden.items() if keys != before[t]]
    if not changed:
        flash(request, "欄位顯示沒有變更。")
        return _back()

    # 沒動到的表不寫也不留稽核：一次存三張的話每按一次就是三筆紀錄，真正改過
    # 的那一筆會被沒變的那兩筆淹掉
    for t in changed:
        cols.save_hidden(session, t, hidden[t], actor=user.username)
        record_action(
            session,
            actor=user.username,
            action="column.update",
            object_type="table_columns",
            object_id=t,
            detail={"hidden": sorted(hidden[t])},
        )
    session.commit()
    names = "、".join(cols.TABLE_NAMES[t] for t in changed)
    flash(request, f"已更新{names}要顯示的欄位。")
    return _back()
