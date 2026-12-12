"""Fixtures for the acceptance suite: one tenant from the calendar fixture, one call per case.

Faults are never ambient: ``calendar_unavailable`` swaps in a calendar that rejects every call,
and ``slot_conflict_after_check`` plants a rival appointment only when the first create runs.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import TRUNCATE_ALL
from tests.evals.loader import Scenario, Suite
from voice_booking.calendar_adapter import (
    BusyEvent,
    CalendarEvent,
    CalendarUnavailable,
    FakeCalendarAdapter,
)
from voice_booking.db import Database
from voice_booking.models import Appointment, Call, Tenant

EVAL_EVENT_PREFIX = "eval:"
RIVAL_NUMBER = "+12025550199"


@dataclass(frozen=True)
class SeededCase:
    tenant_id: uuid.UUID
    call_id: uuid.UUID
    vapi_call_id: str


class _UnavailableCalendar:
    async def list_busy(self, time_min: datetime, time_max: datetime) -> Any:
        raise CalendarUnavailable("eval fixture: calendar unavailable")

    async def find_by_key(self, key: str) -> Any:
        raise CalendarUnavailable("eval fixture: calendar unavailable")

    async def create(self, **kwargs: Any) -> Any:
        raise CalendarUnavailable("eval fixture: calendar unavailable")

    async def move(self, event_id: str, **kwargs: Any) -> Any:
        raise CalendarUnavailable("eval fixture: calendar unavailable")

    async def cancel(self, event_id: str) -> Any:
        raise CalendarUnavailable("eval fixture: calendar unavailable")


class _SlotConflictCalendar(FakeCalendarAdapter):
    """The first create discovers the slot was taken between check and write."""

    def __init__(self, *, plant: Any, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._plant = plant
        self._planted = False

    async def create(self, *, starts_at: datetime, ends_at: datetime, **kwargs: Any) -> Any:
        if not self._planted:
            self._planted = True
            await self._plant(starts_at, ends_at)
        return await super().create(starts_at=starts_at, ends_at=ends_at, **kwargs)


def tenant_values(suite: Suite) -> dict[str, Any]:
    fixture = suite.calendar_fixture
    return {
        "slug": suite.tenant,
        "display_name": "Acceptance HVAC",
        "timezone": suite.timezone,
        "business_hours": {
            **{day: [dict(window) for window in windows] for day, windows in fixture.business_hours.items()},
            "closures": [str(closure) for closure in fixture.closures],
        },
        "services": [
            {"code": code, "label": service.label, "minutes": service.minutes}
            for code, service in fixture.services.items()
        ],
        "transfer_number": "+12025550150",
        "calendar_id": "eval-calendar",
        "phone_number_e164": "+12025550100",
        "vapi_phone_number_id": "eval-phone",
        "booking_window_days": 14,
        "slot_minutes": 30,
        "booking_buffer_minutes": 0,
    }


async def reset_database(database: Database) -> None:
    async with database.session() as session:
        await session.execute(TRUNCATE_ALL)
        await session.commit()


async def seed_tenant(database: Database, suite: Suite) -> uuid.UUID:
    values = tenant_values(suite)
    statement = (
        insert(Tenant.__table__)
        .values(**values)
        .on_conflict_do_update(index_elements=["slug"], set_=values)
        .returning(Tenant.id)
    )
    async with database.session() as session:
        tenant_id = await session.scalar(statement)
        await session.commit()
    return tenant_id


async def seed_case(
    session: AsyncSession, suite: Suite, scenario: Scenario, *, repetition: int
) -> SeededCase:
    tenant = await session.scalar(select(Tenant).where(Tenant.slug == suite.tenant))
    if tenant is None:
        raise RuntimeError("tenant is not seeded; call seed_tenant before seed_case")

    vapi_call_id = f"eval-{scenario.id}-r{repetition}"
    call_id = await session.scalar(
        insert(Call.__table__)
        .values(
            tenant_id=tenant.id,
            vapi_call_id=vapi_call_id,
            from_number=scenario.setup.caller_number,
            to_number=tenant.phone_number_e164,
            finalization_status="open",
            transferred_to_human=False,
        )
        .returning(Call.id)
    )
    for seed in scenario.setup.appointments:
        await session.execute(
            insert(Appointment.__table__).values(
                tenant_id=tenant.id,
                call_id=call_id,
                calendar_event_id=seed.calendar_event_id,
                calendar_event_key=f"{EVAL_EVENT_PREFIX}{seed.id}",
                customer_name=seed.customer_name,
                customer_phone=seed.customer_phone,
                service=seed.service,
                starts_at=seed.starts_at,
                ends_at=seed.ends_at,
                status="booked",
                idempotency_key=f"{EVAL_EVENT_PREFIX}{seed.id}",
            )
        )
    return SeededCase(tenant_id=tenant.id, call_id=call_id, vapi_call_id=vapi_call_id)


def build_calendar(
    database: Database | None, suite: Suite, scenario: Scenario
) -> Any:
    faults = set(scenario.setup.faults)
    if "calendar_unavailable" in faults:
        return _UnavailableCalendar()

    events = [
        CalendarEvent(
            event_id=seed.id,
            key=f"{EVAL_EVENT_PREFIX}{seed.id}",
            starts_at=seed.starts_at,
            ends_at=seed.ends_at,
        )
        for seed in scenario.setup.calendar_events
    ]
    busy: list[BusyEvent] = []
    if "slot_conflict_after_check" in faults and database is not None:
        return _SlotConflictCalendar(
            plant=_planter(database, scenario),
            events=events,
            busy=busy,
        )
    return FakeCalendarAdapter(busy=busy, events=events)


def _planter(database: Database, scenario: Scenario) -> Any:
    async def plant(starts_at: datetime, ends_at: datetime) -> None:
        async with database.session() as session:
            tenant = await session.scalar(select(Tenant).where(Tenant.slug == "hvac"))
            rival_call = await session.scalar(
                insert(Call.__table__)
                .values(
                    tenant_id=tenant.id,
                    vapi_call_id=f"eval-rival-{scenario.id}",
                    from_number=RIVAL_NUMBER,
                    to_number=tenant.phone_number_e164,
                    finalization_status="open",
                    transferred_to_human=False,
                )
                .on_conflict_do_nothing(index_elements=["vapi_call_id"])
                .returning(Call.id)
            )
            if rival_call is None:
                rival_call = await session.scalar(
                    select(Call.id).where(Call.vapi_call_id == f"eval-rival-{scenario.id}")
                )
            await session.execute(
                insert(Appointment.__table__)
                .values(
                    tenant_id=tenant.id,
                    call_id=rival_call,
                    calendar_event_id=f"EVAL-RIVAL-{scenario.id}",
                    calendar_event_key=f"{EVAL_EVENT_PREFIX}rival-{scenario.id}",
                    customer_name=f"Acceptance Rival {scenario.id}",
                    customer_phone=RIVAL_NUMBER,
                    service="diagnostic",
                    starts_at=starts_at,
                    ends_at=ends_at,
                    status="booked",
                    idempotency_key=f"{EVAL_EVENT_PREFIX}rival-{scenario.id}",
                )
                .on_conflict_do_nothing(index_elements=["idempotency_key"])
            )
            await session.commit()

    return plant