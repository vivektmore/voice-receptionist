"""Integration fixtures: a throwaway Postgres (Testcontainers) migrated to head."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, text
from testcontainers.community.postgres import PostgresContainer

from receptionist.config import Settings
from receptionist.db import make_engine

REPO_ROOT = Path(__file__).resolve().parents[2]
POSTGRES_IMAGE = "postgres:16-alpine"
# Rows each test may add; appointment_types is reference data owned by the migration.
TRUNCATE_TEST_DATA = text(
    "TRUNCATE audit_log, calls, appointments, patients, providers, acs_identities "
    "RESTART IDENTITY CASCADE"
)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if Path(str(item.path)).is_relative_to(Path(__file__).parent):
            item.add_marker(pytest.mark.integration)


def alembic_config(engine: Engine) -> Config:
    """Alembic config for the repo's migrations, bound to an existing engine."""
    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.attributes["engine"] = engine
    return config


@pytest.fixture(scope="session")
def postgres_url() -> Iterator[str]:
    with PostgresContainer(POSTGRES_IMAGE, driver="psycopg") as postgres:
        yield postgres.get_connection_url()


@pytest.fixture(scope="session")
def migrated_engine(postgres_url: str) -> Iterator[Engine]:
    engine = make_engine(Settings.model_construct(database_url=postgres_url))
    command.upgrade(alembic_config(engine), "head")
    yield engine
    engine.dispose()


@pytest.fixture
def alembic_cfg(migrated_engine: Engine) -> Config:
    return alembic_config(migrated_engine)


@pytest.fixture
def engine(migrated_engine: Engine) -> Iterator[Engine]:
    """The migrated database, emptied of test data after each test."""
    yield migrated_engine
    with migrated_engine.begin() as connection:
        connection.execute(TRUNCATE_TEST_DATA)
