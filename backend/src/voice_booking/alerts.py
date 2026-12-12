"""Alerts are deduplicated by key, so a retried failure pages the office once."""

import uuid

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.models import Alert


async def raise_alert(
    session: AsyncSession,
    *,
    tenant_id: uuid.UUID,
    alert_type: str,
    severity: str,
    message: str,
    dedup_key: str,
    call_id: uuid.UUID | None = None,
) -> None:
    statement = (
        insert(Alert.__table__)
        .values(
            tenant_id=tenant_id,
            call_id=call_id,
            type=alert_type,
            severity=severity,
            message=message,
            status="open",
            dedup_key=dedup_key,
        )
        .on_conflict_do_nothing(index_elements=["dedup_key"])
    )
    await session.execute(statement)