"""Tenant resolution shared by the tool and webhook routes.

Phone calls carry the Vapi phone-number id, and PSTN numbers an E.164 as well. Chat and web calls
carry neither, so they name the tenant by slug in the assistant metadata.
"""

import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.models import Tenant
from voice_booking.vapi_events import CallRef

PHONE_PATTERN = re.compile(r"\+[1-9]\d{7,14}")


async def resolve_tenant(session: AsyncSession, call: CallRef) -> Tenant | None:
    if call.vapi_phone_number_id:
        conditions = [Tenant.vapi_phone_number_id == call.vapi_phone_number_id]
        if call.to_number:
            if not PHONE_PATTERN.fullmatch(call.to_number):
                return None
            conditions.append(Tenant.phone_number_e164 == call.to_number)
        tenant = await session.scalar(select(Tenant).where(*conditions))
        if tenant is not None:
            return tenant
    if call.tenant_slug:
        return await session.scalar(select(Tenant).where(Tenant.slug == call.tenant_slug))
    return None
