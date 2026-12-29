"""模板、flash 訊息與共用 filter。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import Request
from fastapi.templating import Jinja2Templates

from app.config import BASE_DIR, get_settings
from app.money import format_twd, format_usd

templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))


def fmt_dt(value: datetime | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    """DB 存的是 naive UTC，畫面一律顯示成設定的當地時區。"""
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(ZoneInfo(get_settings().display_timezone)).strftime(fmt)


templates.env.filters["dt"] = fmt_dt
templates.env.filters["usd"] = format_usd
templates.env.filters["twd"] = format_twd


def flash(request: Request, message: str, level: str = "info") -> None:
    # 必須整個重新指派。Starlette 的 Session 只在 __setitem__ 這類方法被呼叫時
    # 才標記 modified，對既有 list 做 in-place append 偵測不到，cookie 就不會
    # 更新 —— 同一個 request 裡的第二則訊息會整個消失。
    request.session["_flash"] = request.session.get("_flash", []) + [[level, message]]


def pop_flashes(request: Request) -> list[list[str]]:
    return request.session.pop("_flash", [])


def static_version() -> str:
    """靜態檔的版本戳，用檔案 mtime。

    加在 <link>/<script> 的網址後面，改完 CSS 重整就一定拿到新的 —— 否則
    瀏覽器會拿著快取裡的舊樣式，而「我明明改了」是最浪費時間的那種爭執。
    """
    newest = 0.0
    for path in (BASE_DIR / "app" / "static").glob("*"):
        newest = max(newest, path.stat().st_mtime)
    return str(int(newest))


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
):
    payload: dict[str, Any] = {
        "request": request,
        "flashes": pop_flashes(request),
        "static_version": static_version(),
    }
    payload.update(context or {})
    return templates.TemplateResponse(request, name, payload, status_code=status_code)
