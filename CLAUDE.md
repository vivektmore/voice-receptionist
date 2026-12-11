# voice-receptionist

AI phone receptionist for a dental clinic, built on Azure (Voice Live, Communication Services) with FastAPI and Postgres.

Swanvik Dental Studio is a fictional dental clinic used as the reference business; all data is synthetic.

## Commands

- Setup: `uv sync`
- Test: `uv run pytest`
- Lint: `uv run ruff check .`
- Type-check: `uv run mypy src`
- Run locally: `docker compose up` (copy `.env.example` to `.env` first)
