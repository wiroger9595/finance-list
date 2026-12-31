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
    table: Annotated[str, Form()],
    # 一欄都沒勾時瀏覽器一個 show 都不會送，所以要有預設值
    show: Annotated[list[str], Form()] = [],  # noqa: B006 —— FastAPI 的表單預設值
):
    if table not in cols.TABLES:
        flash(request, f"沒有「{table}」這張表。", "error")
        return _back()

    chosen = set(show)
    hidden = {c.key for c in cols.all_columns(table) if c.key not in chosen}
    # 一欄都不留的話畫面上只剩表頭，而看到的人分不出那是設定造成的還是沒資料
    if not cols.screen_columns(table, hidden):
        flash(request, f"{cols.TABLE_NAMES[table]}至少要留一欄。", "error")
        return _back()

    cols.save_hidden(session, table, hidden, actor=user.username)
    record_action(
        session,
        actor=user.username,
        action="column.update",
        object_type="table_columns",
        object_id=table,
        detail={"hidden": sorted(hidden)},
    )
    session.commit()
    flash(request, f"已更新{cols.TABLE_NAMES[table]}要顯示的欄位。")
    return _back()
