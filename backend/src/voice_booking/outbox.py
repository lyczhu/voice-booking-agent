"""Durable post-call queue: the webhook only enqueues, the worker executes.

Keys follow the contract's idempotency scheme, so a duplicate or out-of-order report cannot
create a second summary or a second CRM note.
"""

import hashlib
import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.models import Call, PostCallJob

CALL_SCOPED_JOB_TYPES = ("summary", "hubspot_note")


def job_idempotency_key(call_id: uuid.UUID, job_type: str) -> str:
    return hashlib.sha256(f"{call_id}|{job_type}".encode()).hexdigest()


async def enqueue_call_jobs(session: AsyncSession, call: Call) -> None:
    """SMS is not enqueued here: its key includes the appointment id, known only after booking."""
    rows = [
        {
            "tenant_id": call.tenant_id,
            "call_id": call.id,
            "job_type": job_type,
            "status": "pending",
            "idempotency_key": job_idempotency_key(call.id, job_type),
        }
        for job_type in CALL_SCOPED_JOB_TYPES
    ]
    statement = (
        insert(PostCallJob.__table__)
        .values(rows)
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
    )
    await session.execute(statement)