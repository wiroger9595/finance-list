"""FastAPI 進入點。"""

from __future__ import annotations

from fastapi import FastAPI, Request
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from app.auth import NotAuthenticated
from app.config import BASE_DIR, get_settings
from app.routes import auth as auth_routes
from app.routes import data as data_routes
from app.routes import imports as import_routes
from app.routes import mappings as mapping_routes

settings = get_settings()

app = FastAPI(title="Finance List", docs_url=None, redoc_url=None)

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


@app.exception_handler(NotAuthenticated)
async def _redirect_to_login(request: Request, exc: NotAuthenticated):
    return RedirectResponse(f"/login?next={exc.next_url}", status_code=303)


@app.get("/")
async def index():
    return RedirectResponse("/imports", status_code=303)


@app.get("/healthz")
async def healthz():
    return {"ok": True}
