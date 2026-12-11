"""Migrations must build the contract schema, its uniques and the partial slot index."""

import asyncio
from datetime import UTC, datetime

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import func, inspect, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.pool import NullPool

from voice_booking.db import Base
from voice_booking.models import Appointment, Call, Tenant

CONTRACT_TABLES = {
    "alert",
    "appointment",
    "call",
    "callback_task",
    "eval_case_result",
    "eval_run",
    "notification_delivery",
    "post_call_job",
    "tenant",
    "tool_invocation",
    "transfer_attempt",
    "webhook_event",
}

CONTRACT_UNIQUES = {
    "tenant": [{"slug"}, {"phone_number_e164"}, {"vapi_phone_number_id"}],
    "call": [{"vapi_call_id"}],
    "appointment": [{"idempotency_key"}, {"tenant_id", "calendar_event_key"}],
    "tool_invocation": [{"tenant_id", "tool_call_id", "tool_name"}],
    "callback_task": [{"idempotency_key"}],
    "alert": [{"dedup_key"}],
    "webhook_event": [{"payload_hash"}],
    "post_call_job": [{"idempotency_key"}],
    "notification_delivery": [{"idempotency_key"}],
    "eval_case_result": [{"eval_run_id", "case_id", "repetition"}],
}

SLOT = datetime(2026, 3, 9, 14, 0, tzinfo=UTC)


def test_models_cover_contract_tables():
    assert set(Base.metadata.tables) == CONTRACT_TABLES


async def _unique_column_sets(session: AsyncSession, table: str) -> set[frozenset[str]]:
    def _collect(sync_session) -> set[frozenset[str]]:
        inspector = inspect(sync_session.connection())
        found = {frozenset(item["column_names"]) for item in inspector.get_unique_constraints(table)}
        found |= {
            frozenset(item["column_names"])
            for item in inspector.get_indexes(table)
            if item.get("unique")
        }
        return found

    return await session.run_sync(_collect)


@pytest.mark.parametrize(("table", "expected"), CONTRACT_UNIQUES.items())
async def test_unique_constraints_match_contract(db_session: AsyncSession, table, expected):
    found = await _unique_column_sets(db_session, table)

    for columns in expected:
        assert frozenset(columns) in found, f"{table} lacks unique {sorted(columns)}"


async def test_migrated_columns_match_models(db_session: AsyncSession):
    def _collect(sync_session) -> dict[str, set[str]]:
        inspector = inspect(sync_session.connection())
        return {
            name: {column["name"] for column in inspector.get_columns(name)}
            for name in inspector.get_table_names()
            if name in Base.metadata.tables
        }

    in_database = await db_session.run_sync(_collect)

    for name, table in Base.metadata.tables.items():
        assert in_database[name] == {column.name for column in table.columns}, name


async def test_partial_unique_index_covers_active_statuses_only(db_session: AsyncSession):
    indexdef = await db_session.scalar(
        text("select indexdef from pg_indexes where indexname = 'uq_appointment_active_slot'")
    )

    assert indexdef is not None
    assert "UNIQUE INDEX" in indexdef
    assert "(tenant_id, starts_at)" in indexdef
    for active in ("reserved", "calendar_creating", "booked", "needs_reconciliation"):
        assert active in indexdef
    for released in ("cancelled", "failed"):
        assert released not in indexdef


async def test_slot_lookup_index_exists(db_session: AsyncSession):
    indexdef = await db_session.scalar(
        text("select indexdef from pg_indexes where indexname = 'ix_appointment_slot'")
    )

    assert indexdef is not None
    assert "(tenant_id, starts_at, status)" in indexdef


async def test_second_active_appointment_on_same_slot_is_rejected(db_session: AsyncSession):
    tenant_ = await _tenant(db_session)
    call_ = await _call(db_session, tenant_)
    await _appointment(db_session, tenant_, call_, status="reserved", key="first")

    with pytest.raises(IntegrityError):
        await _appointment(db_session, tenant_, call_, status="booked", key="second")

    await db_session.rollback()


async def test_cancelled_and_booked_appointments_share_one_slot(db_session: AsyncSession):
    tenant_ = await _tenant(db_session)
    call_ = await _call(db_session, tenant_)
    await _appointment(db_session, tenant_, call_, status="cancelled", key="old")
    await _appointment(db_session, tenant_, call_, status="booked", key="new")

    count = await db_session.scalar(select(func.count()).select_from(Appointment))

    assert count == 2


async def _table_names(url: str) -> set[str]:
    engine = create_async_engine(url, poolclass=NullPool)
    async with engine.connect() as connection:
        names = await connection.run_sync(
            lambda sync_connection: set(inspect(sync_connection).get_table_names())
        )
    await engine.dispose()
    return names


def test_downgrade_base_drops_every_table(alembic_config: Config, migrated_database: str):
    command.downgrade(alembic_config, "base")

    assert asyncio.run(_table_names(migrated_database)) == {"alembic_version"}

    command.upgrade(alembic_config, "head")
    assert CONTRACT_TABLES <= asyncio.run(_table_names(migrated_database))


async def _tenant(session: AsyncSession) -> Tenant:
    tenant = Tenant(
        slug="hvac",
        display_name="hvac",
        timezone="America/New_York",
        business_hours={"monday": [{"open": "09:00", "close": "17:00"}], "closures": []},
        services=[{"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30}],
        transfer_number="+12025550150",
        calendar_id="calendar@example.com",
        phone_number_e164="+12025550100",
        vapi_phone_number_id="pn-1",
        booking_window_days=14,
        slot_minutes=30,
        booking_buffer_minutes=0,
    )
    session.add(tenant)
    await session.flush()
    return tenant


async def _call(session: AsyncSession, tenant: Tenant) -> Call:
    call = Call(
        tenant_id=tenant.id,
        vapi_call_id="vapi-1",
        from_number="+12025550101",
        to_number="+12025550100",
        finalization_status="open",
    )
    session.add(call)
    await session.flush()
    return call


async def _appointment(
    session: AsyncSession,
    tenant: Tenant,
    call: Call,
    *,
    status: str,
    key: str,
) -> Appointment:
    appointment = Appointment(
        tenant_id=tenant.id,
        call_id=call.id,
        calendar_event_key=f"calendar-{key}",
        customer_name="Acceptance C001",
        customer_phone="+12025550101",
        service="diagnostic",
        starts_at=SLOT,
        ends_at=SLOT,
        status=status,
        idempotency_key=key,
    )
    session.add(appointment)
    await session.flush()
    return appointment