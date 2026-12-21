"""App FastAPI — entrypoint detectado pelo FastAPI Cloud e por `uvicorn`.

Uso local:

    uv run fastapi dev          # modo desenvolvimento (com reload)
    uv run uvicorn app.main:app # modo produção

Deploy no FastAPI Cloud: ``fastapi deploy`` (o entrypoint ``app.main:app``
está configurado em ``[tool.fastapi]`` no pyproject.toml).
"""

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.middleware.sessions import SessionMiddleware

from .codex import build_engine
from .config import Settings, get_settings, resolved_database_url
from .database import init_db
from .live_calls import LiveCallRegistry, purge_live_calls
from .pricing import maintain_telemetry
from .routers import (
    admin,
    anthropic,
    backoffice,
    chat,
    dashboard,
    home,
    images,
    login,
    logout,
    models,
    realtime,
    responses,
    subscription,
)
from .security import generate_api_key
from .subscription import SubscriptionService
from .telemetry import purge_expired

logger = logging.getLogger("chatgpt-proxy")

# O runner do FastAPI Cloud (uvicorn) não configura o root logger: sem isso,
# logs de aplicação (ex.: origem da listagem de /v1/models) nunca saem.
logging.basicConfig(level=logging.INFO)


def _bootstrap_admin_key(settings: Settings) -> None:
    """Garante uma chave de admin disponível.

    Com ``ADMIN_API_KEY`` definida, usa-a. Caso contrário, gera uma aleatória
    no boot e imprime nos logs (única exibição). Em deploy multi-instância
    (FastAPI Cloud) defina a env para que todas as instâncias compartilhem a
    mesma chave.
    """
    if settings.admin_api_key:
        return
    settings.admin_api_key = generate_api_key()
    logger.warning(
        "ADMIN_API_KEY não definida — chave de admin gerada para este boot: %s\n"
        "Defina a env ADMIN_API_KEY para uma chave fixa compartilhada entre instâncias.",
        settings.admin_api_key,
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = app.state.settings
    application_retention = settings.usage_retention_mode == "application"
    init_db()
    if application_retention:
        await asyncio.to_thread(purge_expired)
    _bootstrap_admin_key(settings)
    db_target = resolved_database_url(settings).split("@")[-1]  # oculta credenciais
    logger.info("Proxy pronto (engine=%s, db=%s)", app.state.engine.name, db_target)
    maintenance = None
    if settings.pricing_enabled or application_retention:
        maintenance = asyncio.create_task(
            maintain_telemetry(settings.pricing_enabled, application_retention)
        )
    app.state.live_calls.bind_loop(asyncio.get_running_loop())
    live_purge = asyncio.create_task(purge_live_calls(app.state.live_calls))
    background_tasks = [task for task in (maintenance, live_purge) if task is not None]
    try:
        yield
    finally:
        for task in background_tasks:
            task.cancel()
        for task in background_tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass


def create_app() -> FastAPI:
    settings = get_settings()
    app = FastAPI(title="chatgpt-openai-proxy", version="1.0.0", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = build_engine(settings)
    app.state.subscription = SubscriptionService(settings)
    app.state.live_calls = LiveCallRegistry()

    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.cookie_secret,
        same_site="lax",
        https_only=False,
        max_age=300,
    )

    @app.exception_handler(HTTPException)
    async def http_exception_handler(request: Request, exc: HTTPException):
        # Guards de páginas HTML sinalizam redirect via 3xx + Location.
        if 300 <= exc.status_code < 400 and exc.headers and "Location" in exc.headers:
            return RedirectResponse(exc.headers["Location"], status_code=exc.status_code)
        # Erros no formato {"error": ...} são promovidos ao topo do body,
        # mantendo compatibilidade com clientes OpenAI/Anthropic.
        detail = exc.detail
        if isinstance(detail, dict) and "error" in detail:
            return JSONResponse(status_code=exc.status_code, content={"error": detail["error"]})
        return JSONResponse(status_code=exc.status_code, content={"detail": detail})

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    app.include_router(home.router, tags=["home"])
    app.include_router(dashboard.router, tags=["dashboard"])
    app.include_router(login.router, prefix="/login", tags=["login"])
    app.include_router(logout.router, prefix="/logout", tags=["logout"])
    app.include_router(admin.router, prefix="/admin", tags=["admin"])
    app.include_router(backoffice.router, tags=["backoffice"])
    app.include_router(backoffice.backoffice_router, tags=["backoffice"])
    app.include_router(models.router, prefix="/v1/models", tags=["models"])
    app.include_router(subscription.router, prefix="/v1/usage", tags=["usage"])
    app.include_router(responses.router, prefix="/v1/responses", tags=["responses"])
    app.include_router(chat.router, prefix="/v1/chat/completions", tags=["chat"])
    app.include_router(anthropic.router, prefix="/v1/messages", tags=["anthropic"])
    app.include_router(realtime.router, prefix="/v1/realtime", tags=["realtime"])
    app.include_router(images.router, prefix="/v1/images", tags=["images"])

    return app


app = create_app()
