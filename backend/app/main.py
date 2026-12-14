from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
import logging
import os
import time

AVATARS_DIR = os.environ.get("AVATARS_DIR", "/data/avatars")
ATTACHMENTS_DIR = os.environ.get("ATTACHMENTS_DIR", "/data/attachments")

from .config import settings
from .database import init_db
from .logging_config import setup_logging

# Configure structured JSON logging as early as possible.
setup_logging(os.environ.get("LOG_LEVEL", "INFO"))
_request_logger = logging.getLogger("hermes.request")
from .api.v1 import projects, finance, ai, stats
from .api.v1 import settings as settings_router
from .api.v1 import auth as auth_router
from .api.v1 import users as users_router
from .api.v1 import export as export_router
from .api.v1 import comments as comments_router
from .api.v1 import attachments as attachments_router
from .api.v1 import notifications as notifications_router
from .api.v1 import tranches as tranches_router
from .api.v1 import fact as fact_router
from .api.v1 import mattermost as mattermost_router
from .api.v1 import milestones as milestones_router
from .api.v1 import audit as audit_router
from .api.v1 import knowledge as knowledge_router
from .api.v1 import approval_roles as approval_roles_router
from .api.v1 import coin_rates as coin_rates_router
from .api.v1 import contract_route as contract_route_router
from .api.v1 import orders as orders_router
from .api.v1 import mcp_tokens as mcp_tokens_router
from .api.v1 import mvz as mvz_router
from .api.v1 import bi as bi_router
from .mcp import http as mcp_http
from starlette.routing import Route

app = FastAPI(
    title="Инвестиционный процессор",
    description="API бэкенд для управления инвестиционными проектами",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def request_logging_middleware(request: Request, call_next):
    """Сквозное логирование запросов: метод, путь, статус, длительность.

    Тело запроса НЕ логируется (может содержать конфиденциальные данные).
    """
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = round((time.perf_counter() - start) * 1000, 1)
        _request_logger.exception(
            "request failed",
            extra={"request": {
                "method": request.method,
                "path": request.url.path,
                "ms": duration_ms,
            }},
        )
        raise
    duration_ms = round((time.perf_counter() - start) * 1000, 1)
    _request_logger.info(
        "request",
        extra={"request": {
            "method": request.method,
            "path": request.url.path,
            "status": response.status_code,
            "ms": duration_ms,
        }},
    )
    return response

# API routes
app.include_router(auth_router.router, prefix="/api/v1")
app.include_router(users_router.router, prefix="/api/v1")
app.include_router(projects.router, prefix="/api/v1")
app.include_router(finance.router, prefix="/api/v1")
app.include_router(ai.router, prefix="/api/v1")
app.include_router(stats.router, prefix="/api/v1")
app.include_router(settings_router.router, prefix="/api/v1")
app.include_router(export_router.router, prefix="/api/v1")
app.include_router(comments_router.router, prefix="/api/v1")
app.include_router(attachments_router.router, prefix="/api/v1")
app.include_router(notifications_router.router, prefix="/api/v1")
app.include_router(tranches_router.router, prefix="/api/v1")
app.include_router(fact_router.router, prefix="/api/v1")
app.include_router(mattermost_router.router, prefix="/api/v1")
app.include_router(milestones_router.router, prefix="/api/v1")
app.include_router(audit_router.router, prefix="/api/v1")
app.include_router(approval_roles_router.router, prefix="/api/v1")
app.include_router(coin_rates_router.router, prefix="/api/v1")
app.include_router(contract_route_router.router, prefix="/api/v1")
app.include_router(orders_router.router, prefix="/api/v1")
app.include_router(knowledge_router.router, prefix="/api/v1")
app.include_router(mcp_tokens_router.router, prefix="/api/v1")
app.include_router(mvz_router.router, prefix="/api/v1")
app.include_router(bi_router.router, prefix="/api/v1")


@app.on_event("startup")
def on_startup():
    # Fail fast on insecure production configuration (default SECRET_KEY, CORS *, ...)
    settings.validate_for_production()
    init_db()
    # Маршруты контрактов, запущенные до перехода на веерное согласование.
    try:
        from .database import SessionLocal
        from .services.route_service import activate_waiting_parallel
        db = SessionLocal()
        try:
            activate_waiting_parallel(db)
        finally:
            db.close()
    except Exception:
        logging.getLogger("hermes.route").exception("Не удалось перевести маршруты на веерное согласование")
    # Фоновые напоминания по дедлайнам (запустится только если включено и
    # настроен бот Mattermost; не должно ломать старт приложения).
    try:
        from .services.scheduler_service import start_scheduler
        start_scheduler()
    except Exception:
        logging.getLogger("hermes.scheduler").exception("Не удалось запустить планировщик")
    # Слушатель обычных сообщений/DM боту Hermes (WebSocket). Запустится только
    # если настроен бот Mattermost и включён чат-режим; в одном воркере.
    try:
        from .services.mattermost_bot_service import start_bot_listener
        start_bot_listener()
    except Exception:
        logging.getLogger("hermes.bot_ws").exception("Не удалось запустить слушатель сообщений бота")


@app.on_event("startup")
async def _start_mcp_http():
    # HTTP-транспорт MCP для внешних ИИ-клиентов (/api/mcp). Не должен ломать
    # старт приложения.
    try:
        await mcp_http.endpoint.startup()
    except Exception:
        logging.getLogger("hermes.mcp").exception("Не удалось запустить HTTP MCP-эндпоинт")


@app.on_event("shutdown")
async def _stop_mcp_http():
    await mcp_http.endpoint.shutdown()


# MCP по HTTP (Streamable HTTP, токен в Authorization: Bearer). Регистрируется
# до статического mount("/"), иначе запрос перехватит фронтенд.
app.router.routes.append(Route(mcp_http.MCP_HTTP_PATH, endpoint=mcp_http.endpoint))


@app.get("/api/health")
def health():
    return {"status": "ok", "version": "1.0.0"}


# Serve avatar uploads
os.makedirs(AVATARS_DIR, exist_ok=True)
app.mount("/avatars", StaticFiles(directory=AVATARS_DIR), name="avatars")

# Ensure attachments directory exists (served via authenticated endpoint, not static mount)
os.makedirs(ATTACHMENTS_DIR, exist_ok=True)

# Serve frontend static files in production
frontend_dir = os.path.join(os.path.dirname(__file__), "..", "..", "frontend")
if os.path.isdir(frontend_dir):
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="frontend")
