"""FastAPI 進入點。"""

from __future__ import annotations

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.auth import Forbidden, MustChangePassword, NotAuthenticated
from app.config import BASE_DIR, get_settings
from app.routes import auth as auth_routes
from app.routes import clients as client_routes
from app.routes import contracts as contract_routes
from app.routes import data as data_routes
from app.routes import exports as export_routes
from app.routes import imports as import_routes
from app.routes import mappings as mapping_routes
from app.routes import settings as settings_routes
from app.routes import stats as stats_routes
from app.routes import users as user_routes
from app.schema import describe_pending, pending_revisions
from app.web import render

settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # --reload 不會重跑 run.sh 的 alembic upgrade，但每次 reload 都會重走這裡。
    # 開著 server 的期間長出新 migration 時，這是唯一會講真話的地方
    if pending := pending_revisions():
        raise RuntimeError(describe_pending(pending))
    yield


# openapi_url 也要關：只關 docs_url/redoc_url 的話，完整路由表與表單欄位名
# 仍然不必登入就讀得到（auth 是各 route 自己 Depends，沒有全域 middleware）
app = FastAPI(title="Finance List", docs_url=None, redoc_url=None,
              openapi_url=None, lifespan=lifespan)

# SameSite=lax 讓跨站送來的 POST 不帶 cookie，對這個只有表單的內部系統
# 已足夠擋 CSRF，不必再自己發 token
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    max_age=settings.session_max_age,
    same_site="lax",
    https_only=settings.secure_cookie,
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "app" / "static")), name="static")

app.include_router(auth_routes.router)
app.include_router(import_routes.router)
app.include_router(mapping_routes.router)
app.include_router(data_routes.router)
# 一定要排在 data_routes 後面：/contracts 與 /contracts/export 是它的，先註冊
# 的先匹配
app.include_router(contract_routes.router)
app.include_router(client_routes.router)
app.include_router(export_routes.router)
app.include_router(user_routes.router)
app.include_router(settings_routes.router)
app.include_router(stats_routes.router)


@app.exception_handler(NotAuthenticated)
async def _redirect_to_login(request: Request, exc: NotAuthenticated):
    return RedirectResponse(f"/login?next={exc.next_url}", status_code=303)


@app.exception_handler(MustChangePassword)
async def _redirect_to_password(request: Request, exc: MustChangePassword):
    return RedirectResponse("/account", status_code=303)


@app.exception_handler(Forbidden)
async def _forbidden(request: Request, exc: Forbidden):
    # 專用頁而不是 flash 導回首頁：畫面本來就不該畫出那個按鈕，走到這裡
    # 代表有人直接打端點，要顯眼不要順暢
    return render(
        request, "errors/403.html", {"perm": exc.perm, "user": exc.user}, status_code=403
    )


@app.get("/")
async def index():
    # 首頁是統計頁（Robert 決定，2026-12-30）：每天開第一眼要看的是錢的走勢，
    # 不是匯入紀錄 —— 那是出事時才查的東西
    return RedirectResponse("/stats", status_code=303)


@app.get("/healthz")
async def healthz():
    return {"ok": True}
