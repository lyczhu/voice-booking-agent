"""Callback tasks: one effective task per call, and the outcome the caller actually got."""

import uuid

from sqlalchemy import or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.idempotency import booking_fallback_key, take_message_key
from voice_booking.models import Call, CallbackTask

MESSAGE_TAKEN = "message_taken"
FALLBACK_MESSAGE = "fallback_message"


async def record_callback(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    call_id: uuid.UUID,
    customer_name: str,
    customer_phone: str,
    reason: str,
    best_time: str | None = None,
) -> uuid.UUID:
    key = take_message_key(tenant_id, call_id)
    statement = (
        insert(CallbackTask.__table__)
        .values(
            id=uuid.uuid4(),
            tenant_id=tenant_id,
            call_id=call_id,
            customer_name=customer_name,
            customer_phone=customer_phone,
            reason=reason,
            best_time=best_time,
            status="open",
            idempotency_key=key,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(CallbackTask.__table__.c.id)
    )
    inserted = (await session.execute(statement)).scalar_one_or_none()
    callback_id = inserted or await session.scalar(
        select(CallbackTask.id).where(CallbackTask.idempotency_key == key)
    )

    fallback = await session.scalar(
        select(CallbackTask.id).where(
            CallbackTask.idempotency_key == booking_fallback_key(tenant_id, call_id)
        )
    )
    # A booking that already failed belongs in the fallback bucket; anything the agent achieved
    # earlier in the call (booked, rescheduled, transferred) must not be overwritten by a message.
    await session.execute(
        update(Call)
        .where(Call.id == call_id, or_(Call.outcome.is_(None), Call.outcome.in_(["closed"])))
        .values(outcome=FALLBACK_MESSAGE if fallback is not None else MESSAGE_TAKEN)
    )
    await session.commit()
    return callback_id