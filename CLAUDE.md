# voice-receptionist

AI phone receptionist for a dental clinic, built on Azure (Voice Live, Communication Services) with FastAPI and Postgres.

Swanvik Dental Studio is a fictional dental clinic used as the reference business; all data is synthetic.

## Commands

- Setup: `uv sync`
- Test: `uv run pytest`
- Lint: `uv run ruff check .`
- Type-check: `uv run mypy src`
- Run locally: `docker compose up` (copy `.env.example` to `.env` first)
- Migrate: `uv run alembic upgrade head` (start the database first with `docker compose up -d db`)
- Seed synthetic data: `uv run python scripts/seed.py` (replaces providers, patients and appointments)
- Both read `DATABASE_URL` from the environment; to take it from `.env`, add `--env-file .env` after `uv run`
- Integration tests need Docker (Testcontainers Postgres); skip them with `uv run pytest -m "not integration"`
