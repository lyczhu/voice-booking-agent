"""Shared fixtures: a disposable PostgreSQL 17 container, Alembic runs, and DB sessions."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.community.postgres import PostgresContainer

BACKEND_ROOT = Path(__file__).resolve().parents[1]

TRUNCATE_ALL = text(
    "TRUNCATE eval_case_result, eval_run, transfer_attempt, notification_delivery, post_call_job, "
    "webhook_event, alert, callback_task, tool_invocation, appointment, call, tenant CASCADE"
)


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    with PostgresContainer("postgres:17-alpine", driver="asyncpg") as container:
        yield container.get_connection_url()


@pytest.fixture(scope="session")
def alembic_config(database_url: str) -> Iterator[Config]:
    config = Config(str(BACKEND_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(BACKEND_ROOT / "alembic"))
    patch = pytest.MonkeyPatch()
    patch.setenv("DATABASE_URL", database_url)
    try:
        yield config
    finally:
        patch.undo()


@pytest.fixture(scope="session")
def migrated_database(alembic_config: Config, database_url: str) -> str:
    command.upgrade(alembic_config, "head")
    return database_url


@pytest.fixture
async def db_session(migrated_database: str) -> AsyncIterator[AsyncSession]:
    engine = create_async_engine(migrated_database, poolclass=NullPool)
    async with AsyncSession(engine, expire_on_commit=False) as session:
        try:
            yield session
        finally:
            await session.rollback()
            await session.execute(TRUNCATE_ALL)
            await session.commit()
    await engine.dispose()