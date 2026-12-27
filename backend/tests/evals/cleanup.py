"""Cleanup for one eval scenario: cancel its calendar events, then clear the eval database."""

from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.evals.fixtures import reset_database
from voice_booking.calendar_adapter import CalendarAdapter
from voice_booking.db import Database
from voice_booking.models import Alert, Appointment, CallbackTask

CLEANUP_KEYS = ("calendar_events_removed", "callbacks_removed", "alerts_removed")


def empty_cleanup() -> dict[str, int]:
    return {key: 0 for key in CLEANUP_KEYS}


def merge_cleanup(total: dict[str, int], removed: dict[str, int]) -> dict[str, int]:
    return {key: total.get(key, 0) + removed.get(key, 0) for key in CLEANUP_KEYS}


async def cleanup_scenario(database: Database, calendar: CalendarAdapter) -> dict[str, int]:
    """Delete every calendar event the scenario booked, then clear the eval database.

    A calendar error propagates on purpose: a failed cleanup must fail the run.
    """
    async with database.session() as session:
        event_ids = sorted(
            {
                str(event_id)
                for event_id in await session.scalars(
                    select(Appointment.calendar_event_id).where(
                        Appointment.calendar_event_id.is_not(None)
                    )
                )
            }
        )
        callbacks = await _count(session, CallbackTask)
        alerts = await _count(session, Alert)
    for event_id in event_ids:
        await calendar.cancel(event_id)
    await reset_database(database)
    return {
        "calendar_events_removed": len(event_ids),
        "callbacks_removed": callbacks,
        "alerts_removed": alerts,
    }


async def _count(session: AsyncSession, model: Any) -> int:
    return await session.scalar(select(func.count()).select_from(model)) or 0
