"""FastAPI application entrypoint: the health check and the MCP endpoint at `/mcp`."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import Engine
from starlette.routing import Route

from receptionist import mcp_server
from receptionist.config import Settings, load_settings
from receptionist.db import make_engine
from receptionist.log_setup import configure_logging


def create_app(settings: Settings, engine: Engine | None = None) -> FastAPI:
    """Build the application from already-validated settings.

    Without `engine` the app makes its own from the settings and disposes of it on shutdown.
    """
    database = engine if engine is not None else make_engine(settings)
    mcp_app, mcp_sessions = mcp_server.http_app(
        mcp_server.create_mcp_server(database, settings), settings.access_key
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        try:
            async with mcp_sessions.run():
                yield
        finally:
            if engine is None:
                database.dispose()

    app = FastAPI(title="Swanvik Dental Studio receptionist", lifespan=lifespan)
    app.state.settings = settings
    app.router.routes.append(Route("/mcp", mcp_app, include_in_schema=False))

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def build_app() -> FastAPI:
    """ASGI factory for uvicorn (`--factory`): reads settings at startup, not import."""
    configure_logging()
    return create_app(load_settings())
