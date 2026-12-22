"""FastAPI application entrypoint: the health checks, the MCP endpoint at `/mcp`, the call
page, the front desk page, the calls page and the calling routes (Event Grid, Call
Automation callbacks, the media socket)."""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy import Engine, text
from sqlalchemy.exc import SQLAlchemyError
from starlette.routing import Route

from receptionist import call_page, calling, calls_log, calls_page, front_desk, mcp_server
from receptionist.config import Settings, load_settings
from receptionist.db import make_engine
from receptionist.log_setup import configure_logging
from receptionist.recordings import recording_store

logger = logging.getLogger(__name__)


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
    app.include_router(calling.router)

    @app.get("/health")
    def health() -> JSONResponse:
        """Ready for calls: the app is up and its database answers."""
        try:
            with database.connect() as connection:
                connection.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            logger.error("Health check: the database did not answer: %s", type(exc).__name__)
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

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
