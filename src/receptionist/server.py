"""FastAPI application entrypoint: the health checks, the MCP endpoint at `/mcp`, the call
page, the front desk page, the calls page, the records address and the calling routes (Event
Grid, Call Automation callbacks, the media socket)."""

import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.routing import Route

from receptionist import (
    call_page,
    calling,
    calls_log,
    calls_page,
    front_desk,
    mcp_server,
    records,
)
from receptionist.config import Settings, load_settings
from receptionist.db import make_engine
from receptionist.guards import RateLimiter, client_key
from receptionist.log_setup import configure_logging
from receptionist.recordings import recording_store

logger = logging.getLogger(__name__)

# Platform probes and Azure's signed deliveries are never rate-limited.
UNLIMITED_PREFIXES = ("/health", "/live", "/api/events/")


def create_app(settings: Settings, engine: Engine | None = None) -> FastAPI:
    """Build the application from already-validated settings.

    Without `engine` the app makes its own from the settings and disposes of it on shutdown.
    """
    database = engine if engine is not None else make_engine(settings)
    mcp_app, mcp_sessions = mcp_server.http_app(
        mcp_server.create_mcp_server(database, settings), settings.access_key
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        try:
            async with app.state.calling.running(), mcp_sessions.run():
                yield
        finally:
            await app.state.calling.aclose()
            await app.state.calls_log.aclose()
            if engine is None:
                database.dispose()

    app = FastAPI(title="Swanvik Dental Studio receptionist", lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = database
    # Calls: the hooks and ACS clients on it can be replaced before the app serves.
    calls = calling.Calling.create(settings, database)
    app.state.calling = calls
    # Handoffs ring the front desk page; one that never reached it is stored as missed. The
    # front desk listens for finished calls on its own, so the app's `on_call_finished`
    # stays free to replace.
    desk = front_desk.FrontDesk(calls, front_desk.FrontDeskStore(database))
    app.state.front_desk = desk
    calls.hooks.on_handoff = desk.provider
    calls.hooks.on_call_event = desk.on_call_event
    calls.hooks.finish_listeners.append(desk.call_finished)
    # Every call's record, and its recording, for the calls page and the log.
    log = calls_log.CallsLog(calls, database, recording_store(settings))
    app.state.calls_log = log
    calls.hooks.on_call_finished = log.save_call
    calls.hooks.on_call_abandoned = log.call_abandoned
    calls.hooks.on_recording_ready = log.recording_ready
    app.router.routes.append(Route("/mcp", mcp_app, include_in_schema=False))
    app.include_router(call_page.router)
    app.include_router(front_desk.router)
    app.include_router(calls_page.router)
    app.include_router(records.router)
    app.include_router(calling.router)
    limiter = RateLimiter(settings.rate_limit_per_minute)

    @app.middleware("http")
    async def rate_limit(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if not request.url.path.startswith(UNLIMITED_PREFIXES):
            key = client_key(request, settings.trusted_proxy_hops)
            now = time.monotonic()
            if not limiter.allow(key, now):
                return JSONResponse(
                    {"error": "rate limit exceeded"},
                    status_code=429,
                    headers={"Retry-After": str(limiter.retry_after(key, now))},
                )
        return await call_next(request)

    @app.get("/health")
    def health() -> JSONResponse:
        """Ready for calls: the app is up and its database answers."""
        try:
            with database.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            logger.error("Health check: the database did not answer: %s", type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        automation = "paused" if settings.automation_paused else "on"
        return JSONResponse({"status": "ok", "automation": automation})

    @app.get("/live")
    def live() -> dict[str, str]:
        """The process responds. Leaves the database out: the platform restarts the app when
        this fails, and a restart cuts off the calls in progress."""
        return {"status": "ok"}

    return app


def build_app() -> FastAPI:
    """ASGI factory for uvicorn (`--factory`): reads settings at startup, not import."""
    configure_logging()
    return create_app(load_settings())
