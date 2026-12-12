"""Shared fixtures: a disposable PostgreSQL 17 container, Alembic runs, and DB sessions."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool
from testcontainers.community.postgres import PostgresContainer

from voice_booking.bootstrap import bootstrap_tenant
from voice_booking.config import Settings, get_settings
from voice_booking.models import Call, Tenant

BACKEND_ROOT = Path(__file__).resolve().parents[1]

TRUNCATE_ALL = text(
    "TRUNCATE eval_case_result, eval_run, transfer_attempt, notification_delivery, post_call_job, "
    "webhook_event, alert, callback_task, tool_invocation, appointment, call, tenant CASCADE"
)

TENANT_SETTINGS = {
    "tenant_name": "hvac",
    "tenant_timezone": "America/New_York",
    "tenant_phone_number": "+12025550100",
    "tenant_transfer_number": "+12025550150",
    "tenant_booking_window_days": 14,
    "tenant_slot_minutes": 30,
    "vapi_phone_number_id": "pn-1",
    "google_calendar_id": "calendar@example.com",
}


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


@pytest.fixture
async def tenant_and_call(db_session: AsyncSession) -> tuple[Tenant, Call]:
    tenant = Tenant(
        slug="hvac",
        display_name="HVAC",
        timezone="America/New_York",
        business_hours={"closures": []},
        services=[{"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30}],
        transfer_number="+12025550150",
        calendar_id="calendar-1",
        phone_number_e164="+12025550100",
        vapi_phone_number_id="pn-1",
        booking_window_days=14,
        slot_minutes=30,
        booking_buffer_minutes=0,
    )
    db_session.add(tenant)
    await db_session.flush()
    call = Call(
        tenant_id=tenant.id,
        vapi_call_id="vapi-call-1",
        from_number="+12025550101",
        to_number="+12025550100",
        finalization_status="final",
        transferred_to_human=False,
    )
    db_session.add(call)
    await db_session.flush()
    return tenant, call


async def _run(url: str, statement: Any) -> list[dict[str, Any]]:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.connect() as connection:
        result = await connection.execute(text(statement) if isinstance(statement, str) else statement)
        rows = result.mappings().all() if result.returns_rows else []
        await connection.commit()
    await engine.dispose()
    return [dict(row) for row in rows]


@pytest.fixture
def run_sql(migrated_database: str) -> Callable[[Any], list[dict[str, Any]]]:
    """Run SQL (or a SQLAlchemy statement) from a synchronous test against the container."""

    def _execute(statement: Any) -> list[dict[str, Any]]:
        return asyncio.run(_run(migrated_database, statement))

    return _execute


@pytest.fixture
def seeded_database(migrated_database: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """Point the app at the migrated container with one bootstrapped tenant."""
    monkeypatch.setenv("DATABASE_URL", migrated_database)
    monkeypatch.setenv("APP_PROFILE", "local")
    monkeypatch.setenv("EVAL_CLOCK_UTC", "2026-03-09T13:00:00Z")
    monkeypatch.delenv("VAPI_HMAC_SECRET", raising=False)
    monkeypatch.delenv("VAPI_VERIFY_SIGNATURE", raising=False)
    get_settings.cache_clear()

    async def _truncate_and_seed() -> None:
        engine: AsyncEngine = create_async_engine(migrated_database, poolclass=NullPool)
        async with engine.begin() as connection:
            await connection.execute(TRUNCATE_ALL)
            await connection.run_sync(
                lambda sync: bootstrap_tenant(sync, Settings(app_profile="local", **TENANT_SETTINGS))
            )
        await engine.dispose()

    asyncio.run(_truncate_and_seed())
    yield migrated_database
    get_settings.cache_clear()