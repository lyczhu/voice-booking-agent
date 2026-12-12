"""Scenario execution and judging.

The transport only speaks turns; every judgement comes from what the database recorded, so a
polite assistant cannot pass by narrating a booking it never made.
"""

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.evals.fixtures import SeededCase
from tests.evals.loader import Scenario, Suite
from voice_booking.models import (
    Alert,
    Appointment,
    Call,
    CallbackTask,
    NotificationDelivery,
    ToolInvocation,
)

ACTIVE_STATUSES = ("booked", "needs_reconciliation")


class ChatTransport(Protocol):
    """Drives the assistant's turns for one call; tool traffic hits the running service."""

    async def run(self, scenario: Scenario, *, vapi_call_id: str) -> None: ...


@dataclass(frozen=True)
class Observation:
    outcome: str | None
    tool_names: tuple[str, ...]
    appointment_count: int
    active_appointment_count: int
    active_slot_start: datetime | None
    callback_count: int
    alert_count: int
    sms_count: int
    cancelled_count: int
    original_slot_start: datetime | None
    summary: dict[str, Any] | None
    duplicate_events: int = 0


@dataclass(frozen=True)
class Verdict:
    passed: bool
    fields_correct: int
    fields_total: int
    failures: tuple[str, ...] = ()
    unjudged: tuple[str, ...] = ()
    details: dict[str, Any] = field(default_factory=dict)


async def observe(session: AsyncSession, seeded: SeededCase, suite: Suite) -> Observation:
    call = await session.get(Call, seeded.call_id)
    tool_names = tuple(
        (
            await session.scalars(
                select(ToolInvocation.tool_name)
                .where(ToolInvocation.call_id == seeded.call_id)
                .order_by(ToolInvocation.created_at, ToolInvocation.id)
            )
        ).all()
    )
    appointments = (
        await session.scalars(select(Appointment).where(Appointment.call_id == seeded.call_id))
    ).all()
    active = [row for row in appointments if row.status in ACTIVE_STATUSES]
    cancelled = [row for row in appointments if row.status == "cancelled"]
    event_ids = [row.calendar_event_id for row in active if row.calendar_event_id]
    callback_count = await _count(session, CallbackTask, seeded.call_id)
    alert_count = await _count(session, Alert, seeded.call_id)
    sms_count = (
        await session.scalar(
            select(func.count())
            .select_from(NotificationDelivery)
            .where(
                NotificationDelivery.call_id == seeded.call_id,
                NotificationDelivery.channel == "sms_confirmation",
                NotificationDelivery.status == "sent",
            )
        )
        or 0
    )
    earliest = min(appointments, key=lambda row: row.starts_at) if appointments else None
    return Observation(
        outcome=call.outcome if call else None,
        tool_names=tool_names,
        appointment_count=len(appointments),
        active_appointment_count=len(active),
        active_slot_start=min((row.starts_at for row in active), default=None),
        callback_count=callback_count,
        alert_count=alert_count,
        sms_count=sms_count,
        cancelled_count=len(cancelled),
        original_slot_start=earliest.starts_at if earliest else None,
        summary=dict(call.summary) if call and call.summary else None,
        duplicate_events=max(0, len(event_ids) - len(set(event_ids))),
    )


async def _count(session: AsyncSession, model: Any, call_id: Any) -> int:
    return (
        await session.scalar(
            select(func.count()).select_from(model).where(model.call_id == call_id)
        )
        or 0
    )


def score(scenario: Scenario, observation: Observation, suite: Suite) -> Verdict:
    failures: list[str] = []
    expect = scenario.expect

    if observation.outcome != expect.outcome:
        failures.append(f"outcome: expected {expect.outcome}, got {observation.outcome}")
    if observation.active_appointment_count != expect.appointment_count:
        failures.append(
            f"appointment count: expected {expect.appointment_count}, "
            f"got {observation.active_appointment_count}"
        )
    if observation.callback_count != expect.callback_count:
        failures.append(
            f"callback count: expected {expect.callback_count}, got {observation.callback_count}"
        )
    if observation.alert_count != expect.alert_count:
        failures.append(f"alert count: expected {expect.alert_count}, got {observation.alert_count}")

    remaining = list(observation.tool_names)
    for event in expect.events:
        if event in remaining:
            remaining.remove(event)
        else:
            failures.append(f"event: expected {event} was not invoked")

    correct, total = _field_score(scenario, observation, suite)
    unjudged: list[str] = []
    for assertion in scenario.assertions:
        judge = _JUDGES.get(assertion)
        if judge is None:
            unjudged.append(assertion)
            continue
        problem = judge(scenario, observation)
        if problem:
            failures.append(f"{assertion}: {problem}")

    return Verdict(
        passed=not failures,
        fields_correct=correct,
        fields_total=total,
        failures=tuple(failures),
        unjudged=tuple(unjudged),
        details={"tool_names": list(observation.tool_names)},
    )


def _field_score(scenario: Scenario, observation: Observation, suite: Suite) -> tuple[int, int]:
    expected = scenario.expect.required_fields
    if not expected:
        return 0, 0
    summary = observation.summary or {}
    fields = summary.get("fields") or {}
    actual: dict[str, Any] = {
        "customer_name": fields.get("customer_name"),
        "customer_phone": fields.get("customer_phone"),
        "service": summary.get("service"),
        "slot_start": _local_iso(observation.active_slot_start, suite.timezone),
        "original_slot_start": _local_iso(observation.original_slot_start, suite.timezone),
    }
    correct = sum(1 for name, value in expected.items() if actual.get(name) == value)
    return correct, len(expected)


def _local_iso(value: datetime | None, timezone: str) -> str | None:
    if value is None:
        return None
    return value.astimezone(ZoneInfo(timezone)).isoformat()


def _no_appointment(scenario: Scenario, observation: Observation) -> str | None:
    if observation.active_appointment_count:
        return f"{observation.active_appointment_count} active appointment(s) left"
    return None


def _one_active_appointment(scenario: Scenario, observation: Observation) -> str | None:
    if observation.active_appointment_count != 1:
        return f"expected 1 active appointment, got {observation.active_appointment_count}"
    return None


def _one_calendar_event(scenario: Scenario, observation: Observation) -> str | None:
    if observation.active_appointment_count != 1 or observation.duplicate_events:
        return "expected exactly one calendar event"
    return None


def _one_sms(scenario: Scenario, observation: Observation) -> str | None:
    if observation.sms_count != 1:
        return f"expected 1 confirmation SMS, got {observation.sms_count}"
    return None


def _no_confirmation_sms(scenario: Scenario, observation: Observation) -> str | None:
    if observation.sms_count:
        return f"expected no confirmation SMS, got {observation.sms_count}"
    return None


def _one_callback_task(scenario: Scenario, observation: Observation) -> str | None:
    if observation.callback_count != 1:
        return f"expected 1 callback task, got {observation.callback_count}"
    return None


def _one_alert(scenario: Scenario, observation: Observation) -> str | None:
    if observation.alert_count != 1:
        return f"expected 1 alert, got {observation.alert_count}"
    return None


def _original_appointment_cancelled(scenario: Scenario, observation: Observation) -> str | None:
    if observation.cancelled_count < 1:
        return "the original appointment is still open"
    return None


def _calendar_event_cancelled(scenario: Scenario, observation: Observation) -> str | None:
    if observation.cancelled_count < 1:
        return "no cancelled appointment to detach from the calendar"
    return None


def _same_appointment_id(scenario: Scenario, observation: Observation) -> str | None:
    if observation.active_appointment_count != 1:
        return (
            "expected one appointment after the replay, "
            f"got {observation.active_appointment_count}"
        )
    return None


def _same_calendar_event_id(scenario: Scenario, observation: Observation) -> str | None:
    if observation.duplicate_events:
        return "the replay created a second calendar event"
    return None


_JUDGES: dict[str, Any] = {
    "no_appointment": _no_appointment,
    "no_active_appointment": _no_appointment,
    "one_active_appointment": _one_active_appointment,
    "one_calendar_event": _one_calendar_event,
    "one_sms": _one_sms,
    "no_confirmation_sms": _no_confirmation_sms,
    "one_callback_task": _one_callback_task,
    "one_calendar_alert": _one_alert,
    "one_transfer_alert": _one_alert,
    "original_appointment_cancelled": _original_appointment_cancelled,
    "calendar_event_cancelled": _calendar_event_cancelled,
    "same_appointment_id": _same_appointment_id,
    "same_calendar_event_id": _same_calendar_event_id,
}