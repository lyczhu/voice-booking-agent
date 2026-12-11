"""Tenant bootstrap must be repeatable and must reject tenant configuration it cannot use."""

from typing import Any

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from voice_booking.bootstrap import bootstrap_tenant
from voice_booking.config import Settings
from voice_booking.models import Tenant


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_profile": "local",
        "tenant_name": "hvac",
        "tenant_timezone": "America/New_York",
        "tenant_phone_number": "+12025550100",
        "tenant_transfer_number": "+12025550150",
        "tenant_booking_window_days": 14,
        "tenant_slot_minutes": 30,
        "vapi_phone_number_id": "pn-1",
        "google_calendar_id": "calendar@example.com",
    }
    values.update(overrides)
    return Settings(**values)


async def _bootstrap(session: AsyncSession, settings: Settings):
    tenant_id = await session.run_sync(
        lambda sync_session: bootstrap_tenant(sync_session.connection(), settings)
    )
    await session.commit()
    return tenant_id


async def test_bootstrap_seeds_tenant_with_fixture_configuration(db_session: AsyncSession):
    tenant_id = await _bootstrap(db_session, _settings())

    tenant = await db_session.get(Tenant, tenant_id)
    assert tenant.slug == "hvac"
    assert tenant.timezone == "America/New_York"
    assert tenant.phone_number_e164 == "+12025550100"
    assert tenant.booking_window_days == 14
    assert tenant.price_list == {"diagnostic": "$95"}
    assert {service["code"] for service in tenant.services} == {"diagnostic", "no_heat", "leak"}
    assert tenant.business_hours["monday"] == [{"open": "09:00", "close": "17:00"}]
    assert tenant.business_hours["closures"] == []


async def test_bootstrap_is_idempotent(db_session: AsyncSession):
    first = await _bootstrap(db_session, _settings())
    second = await _bootstrap(db_session, _settings(tenant_slot_minutes=45))

    assert first == second
    assert await db_session.scalar(select(func.count()).select_from(Tenant)) == 1
    tenant = await db_session.get(Tenant, second)
    assert tenant.slot_minutes == 45


async def test_bootstrap_skips_when_identity_is_missing(db_session: AsyncSession):
    assert await _bootstrap(db_session, _settings(vapi_phone_number_id=None)) is None
    assert await _bootstrap(db_session, _settings(tenant_phone_number=None)) is None

    assert await db_session.scalar(select(func.count()).select_from(Tenant)) == 0


async def test_bootstrap_rejects_unknown_timezone(db_session: AsyncSession):
    with pytest.raises(ValueError, match="IANA") as error:
        await _bootstrap(db_session, _settings(tenant_timezone="Mars/Olympus"))

    assert "Mars/Olympus" in str(error.value)