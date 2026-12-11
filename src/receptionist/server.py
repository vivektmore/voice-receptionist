"""FastAPI application entrypoint."""

from fastapi import FastAPI

from receptionist.config import Settings, load_settings


def create_app(settings: Settings) -> FastAPI:
    """Build the application from already-validated settings."""
    app = FastAPI(title="Swanvik Dental Studio receptionist")
    app.state.settings = settings

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    return app


def build_app() -> FastAPI:
    """ASGI factory for uvicorn (`--factory`): reads settings at startup, not import."""
    return create_app(load_settings())
