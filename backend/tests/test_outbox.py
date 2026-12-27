"""The outbox is the only place post-call work happens: ordered, retried, and side-effect light."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select

from voice_booking.booking import book_appointment
from voice_booking.calendar_adapter import FakeCalendarAdapter
from voice_booking.config import Settings
from voice_booking.db import Database
from voice_booking.models import (
    Alert,
    Appointment,
    CallbackTask,
    NotificationDelivery,
    PostCallJob,
)
from voice_booking.observability import mask_phone
from voice_booking.outbox import OutboxWorker, enqueue_call_jobs, enqueue_sms_confirmation

NOW = datetime(2026, 3, 9, 15, 0, tzinfo=UTC)
SLOT = datetime(2026, 3, 9, 14, 0, tzinfo=UTC)
NAME = "Acceptance C001"
PHONE = "+12025550101"
CALL_ID = "vapi-call-1"

CONFIGURED = Settings(
    app_profile="local",
    llm_api_key="llm-key",
    summary_model="gpt-test",
    hubspot_token="hubspot-token",
    twilio_account_sid="AC123",
    twilio_auth_token="twilio-token",
    twilio_from_number="+12025550199",
)


class EventLog(list):
    def add(self, name: str) -> None:
        self.append(name)


class StubGenerator:
    def __init__(self, log: EventLog, failures: int = 0) -> None:
        self.log = log
        self.failures = failures

    async def generate(self, transcript: str) -> dict:
        self.log.add("summary")
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError("openai is down")
        return {
            "intent": "new_appointment",
            "outcome": "closed",
            "service": "diagnostic",
            "fields": {
                "customer_name": NAME,
                "customer_phone": PHONE,
                "slot_start": "2026-03-09T10:00:00-04:00",
                "appointment_id": None,
            },
            "flags": [],
            "next_action": "Send confirmation",
            "fallback": False,
        }


class StubNotifier:
    def __init__(self, log: EventLog, *, note_failures: int = 0, sms_failures: int = 0) -> None:
        self.log = log
        self.note_failures = note_failures
        self.sms_failures = sms_failures

    async def note(self, *, phone: str, body: str) -> str:
        self.log.add("note")
        if self.note_failures > 0:
            self.note_failures -= 1
            raise RuntimeError("hubspot is down")
        return "note-1"

    async def sms(self, *, to: str, body: str) -> str:
        self.log.add("sms")
        if self.sms_failures > 0:
            self.sms_failures -= 1
            raise RuntimeError("twilio is down")
        return "sid-1"


def _worker(database_url: str, settings: Settings, generator, notifier) -> OutboxWorker:
    return OutboxWorker(
        Database.from_url(database_url),
        settings,
        generator=generator,
        notifier=notifier,
        calendar=FakeCalendarAdapter(),
    )


async def _enqueue_all(session, tenant, call) -> None:
    call.transcript = [{"role": "user", "message": "My boiler is leaking."}]
    await session.commit()
    await enqueue_call_jobs(session, call)
    await session.commit()


async def _booked_appointment(session, tenant, call) -> Appointment:
    calendar = FakeCalendarAdapter()
    result = await book_appointment(
        session,
        calendar,
        tenant=tenant,
        call_id=call.id,
        service="diagnostic",
        starts_at=SLOT,
        customer_name=NAME,
        customer_phone=PHONE,
        now_utc=NOW,
    )
    assert result.status == "booked"
    return await session.get(Appointment, result.appointment_id)


async def _jobs(session) -> dict[str, PostCallJob]:
    return {
        job.job_type: job
        for job in await session.scalars(select(PostCallJob).order_by(PostCallJob.created_at))
    }


async def test_enqueue_is_idempotent(db_session, tenant_and_call):
    tenant, call = tenant_and_call

    await enqueue_call_jobs(db_session, call)
    await enqueue_call_jobs(db_session, call)
    await db_session.commit()

    count = await db_session.scalar(select(func.count()).select_from(PostCallJob))
    assert count == 2


async def test_worker_runs_summary_then_note_then_sms(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    worker = _worker(
        migrated_database,
        CONFIGURED,
        StubGenerator(log),
        StubNotifier(log),
    )

    handled = await worker.run_once(now_utc=NOW)

    assert handled == 3
    assert log == ["summary", "note", "sms"]
    jobs = await _jobs(db_session)
    assert {job.status for job in jobs.values()} == {"succeeded"}
    await db_session.refresh(call)
    assert call.summary["outcome"] == "booked"
    deliveries = await db_session.scalars(
        select(NotificationDelivery).order_by(NotificationDelivery.channel)
    )
    channels = [delivery.channel for delivery in deliveries]
    assert channels == ["hubspot_note", "sms_confirmation"]
    assert all(delivery.status == "sent" for delivery in deliveries)


async def test_note_and_sms_wait_for_a_successful_summary(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    generator = StubGenerator(log, failures=1)
    worker = _worker(migrated_database, CONFIGURED, generator, StubNotifier(log))

    await worker.run_once(now_utc=NOW)

    assert log == ["summary"]
    jobs = await _jobs(db_session)
    assert jobs["summary"].status == "pending"
    assert jobs["summary"].attempt_count == 1
    assert jobs["summary"].next_attempt_at is not None
    assert jobs["hubspot_note"].status == "pending"
    assert jobs["sms_confirmation"].status == "pending"

    await worker.run_once(now_utc=NOW + timedelta(minutes=5))

    assert log == ["summary", "summary", "note", "sms"]


async def test_three_failures_alert_once_and_never_touch_the_outcome(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    call.outcome = "message_taken"
    await _enqueue_all(db_session, tenant, call)
    log = EventLog()
    worker = _worker(migrated_database, CONFIGURED, StubGenerator(log, failures=99), StubNotifier(log))

    for round_number in range(3):
        await worker.run_once(now_utc=NOW + timedelta(minutes=5 * round_number))

    jobs = await _jobs(db_session)
    assert jobs["summary"].status == "failed"
    assert jobs["summary"].attempt_count == 3
    assert jobs["summary"].last_error
    alerts = await db_session.scalar(select(func.count()).select_from(Alert))
    assert alerts == 1
    await db_session.refresh(call)
    assert call.outcome == "message_taken"
    assert call.summary["fallback"] is True
    assert call.summary["outcome"] == "message_taken"


async def test_note_failure_alerts_without_changing_the_outcome(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    call.outcome = "booked"
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    worker = _worker(
        migrated_database, CONFIGURED, StubGenerator(log), StubNotifier(log, note_failures=99)
    )

    for round_number in range(3):
        await worker.run_once(now_utc=NOW + timedelta(minutes=5 * round_number))

    jobs = await _jobs(db_session)
    assert jobs["summary"].status == "succeeded"
    assert jobs["hubspot_note"].status == "failed"
    # A terminal CRM failure stops blocking the later node but never blocks the outcome.
    assert jobs["sms_confirmation"].status == "succeeded"
    await db_session.refresh(call)
    assert call.outcome == "booked"
    alert = await db_session.scalar(select(Alert))
    assert alert.type == "outbox_failure"


async def test_note_falls_back_to_the_callback_phone(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    call.outcome = "message_taken"
    await enqueue_call_jobs(db_session, call)
    jobs = await _jobs(db_session)
    jobs["summary"].status = "succeeded"
    db_session.add(
        CallbackTask(
            tenant_id=tenant.id,
            call_id=call.id,
            customer_name=NAME,
            customer_phone=PHONE,
            reason="Needs a diagnostic visit after hours.",
            idempotency_key="callback-phone-test",
        )
    )
    await db_session.commit()
    # The worker writes through its own session, so the cached rows must be reloaded.
    db_session.expire_all()
    log = EventLog()
    worker = _worker(migrated_database, CONFIGURED, StubGenerator(log), StubNotifier(log))

    await worker.run_once(now_utc=NOW)

    assert log == ["note"]
    jobs = await _jobs(db_session)
    assert jobs["hubspot_note"].status == "succeeded"
    delivery = await db_session.scalar(
        select(NotificationDelivery).where(NotificationDelivery.channel == "hubspot_note")
    )
    assert delivery.recipient_ref == mask_phone(PHONE)


async def test_sms_is_skipped_without_a_booked_appointment(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    log = EventLog()
    await enqueue_sms_confirmation(
        db_session, tenant_id=tenant.id, call_id=call.id, appointment_id=None
    )
    await db_session.commit()
    worker = _worker(migrated_database, CONFIGURED, StubGenerator(log), StubNotifier(log))

    await worker.run_once(now_utc=NOW)

    jobs = await _jobs(db_session)
    assert jobs["sms_confirmation"].status == "skipped"
    assert await db_session.scalar(select(func.count()).select_from(Alert)) == 0
    assert await db_session.scalar(select(func.count()).select_from(NotificationDelivery)) == 0


async def test_sms_is_skipped_when_twilio_is_unconfigured(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    worker = _worker(
        migrated_database,
        Settings(
            app_profile="local",
            llm_api_key="key",
            summary_model="gpt-test",
            hubspot_token="hubspot-token",
        ),
        StubGenerator(log),
        StubNotifier(log),
    )

    await worker.run_once(now_utc=NOW)

    assert log == ["summary", "note"]
    jobs = await _jobs(db_session)
    assert jobs["sms_confirmation"].status == "skipped"
    assert await db_session.scalar(select(func.count()).select_from(Alert)) == 0


async def test_note_is_skipped_when_hubspot_is_unconfigured(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    worker = _worker(
        migrated_database,
        Settings(app_profile="local", llm_api_key="key", summary_model="gpt-test"),
        StubGenerator(log),
        StubNotifier(log),
    )

    await worker.run_once(now_utc=NOW)

    assert log == ["summary"]
    jobs = await _jobs(db_session)
    assert jobs["summary"].status == "succeeded"
    assert jobs["hubspot_note"].status == "skipped"
    assert jobs["sms_confirmation"].status == "skipped"
    assert await db_session.scalar(select(func.count()).select_from(Alert)) == 0


async def test_summary_is_skipped_when_no_llm_is_configured(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    call.outcome = "booked"
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    worker = _worker(
        migrated_database,
        Settings(
            app_profile="local",
            hubspot_token="hubspot-token",
            twilio_account_sid="AC123",
            twilio_auth_token="twilio-token",
            twilio_from_number="+12025550199",
        ),
        None,
        StubNotifier(log),
    )

    await worker.run_once(now_utc=NOW)

    assert log == ["note", "sms"]
    jobs = await _jobs(db_session)
    assert jobs["summary"].status == "skipped"
    assert jobs["hubspot_note"].status == "succeeded"
    assert jobs["sms_confirmation"].status == "succeeded"
    assert await db_session.scalar(select(func.count()).select_from(Alert)) == 0


async def test_succeeded_jobs_are_not_executed_twice(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    await _enqueue_all(db_session, tenant, call)
    await _booked_appointment(db_session, tenant, call)
    log = EventLog()
    worker = _worker(migrated_database, CONFIGURED, StubGenerator(log), StubNotifier(log))

    await worker.run_once(now_utc=NOW)
    handled = await worker.run_once(now_utc=NOW)

    assert handled == 0
    assert log == ["summary", "note", "sms"]


async def test_booking_enqueues_exactly_one_sms_confirmation(db_session, tenant_and_call):
    tenant, call = tenant_and_call
    appointment = await _booked_appointment(db_session, tenant, call)

    await enqueue_sms_confirmation(
        db_session, tenant_id=tenant.id, call_id=call.id, appointment_id=appointment.id
    )
    await enqueue_sms_confirmation(
        db_session, tenant_id=tenant.id, call_id=call.id, appointment_id=appointment.id
    )
    await db_session.commit()

    jobs = await db_session.scalars(select(PostCallJob))
    assert [job.job_type for job in jobs] == ["sms_confirmation"]


async def test_worker_maintenance_releases_an_expired_placeholder(
    db_session, tenant_and_call, migrated_database
):
    tenant, call = tenant_and_call
    stale = Appointment(
        tenant_id=tenant.id,
        call_id=call.id,
        calendar_event_key="stale-key",
        customer_name=NAME,
        customer_phone=PHONE,
        service="diagnostic",
        starts_at=SLOT,
        ends_at=SLOT + timedelta(minutes=30),
        status="reserved",
        idempotency_key="stale-key",
        created_at=NOW - timedelta(seconds=60),
    )
    db_session.add(stale)
    await db_session.commit()
    log = EventLog()
    worker = _worker(migrated_database, CONFIGURED, StubGenerator(log), StubNotifier(log))

    await worker.run_maintenance(now_utc=NOW)

    await db_session.refresh(stale)
    assert stale.status == "failed"
    assert stale.failure_code == "reservation_expired"
    assert log == []