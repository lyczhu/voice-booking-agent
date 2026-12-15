"""Tenant seed shared by the seed migration and application startup."""

import re
import uuid
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from voice_booking.config import Settings
from voice_booking.models import Tenant

# Seed configuration of the default tenant; the acceptance suite books against exactly these hours.
DEFAULT_BUSINESS_HOURS: dict[str, Any] = {
    "monday": [{"open": "09:00", "close": "17:00"}],
    "tuesday": [{"open": "09:00", "close": "17:00"}],
    "wednesday": [{"open": "09:00", "close": "17:00"}],
    "thursday": [{"open": "09:00", "close": "17:00"}],
    "friday": [{"open": "09:00", "close": "17:00"}],
    "saturday": [{"open": "09:00", "close": "15:00"}],
    "sunday": [{"open": "09:00", "close": "17:00"}],
    "closures": [],
}

DEFAULT_SERVICES: list[dict[str, Any]] = [
    {"code": "diagnostic", "label": "Diagnostic visit", "minutes": 30},
    {"code": "no_heat", "label": "No-heat repair", "minutes": 60},
    {"code": "leak", "label": "Leak repair", "minutes": 60},
]

DEFAULT_PRICE_LIST: dict[str, Any] = {"diagnostic": "$95"}

# Values without which a tenant row cannot be resolved or booked against. When any is
# absent the seed is skipped instead of failing, so local runs and tests stay usable.
REQUIRED_SETTINGS = (
    "vapi_phone_number_id",
    "tenant_phone_number",
    "tenant_timezone",
    "tenant_transfer_number",
    "tenant_booking_window_days",
    "tenant_slot_minutes",
    "google_calendar_id",
)


def bootstrap_tenant(connection: Connection, settings: Settings) -> uuid.UUID | None:
    """Insert or update the tenant row keyed by the Vapi phone number id."""
    values = _tenant_values(settings)
    if values is None:
        return None
    updates = {
        name: value for name, value in values.items() if name != "vapi_phone_number_id"
    } | {"updated_at": func.now()}
    statement = (
        insert(Tenant.__table__)
        .values(**values)
        .on_conflict_do_update(index_elements=["vapi_phone_number_id"], set_=updates)
        .returning(Tenant.__table__.c.id)
    )
    return connection.execute(statement).scalar_one()


def _tenant_values(settings: Settings) -> dict[str, Any] | None:
    if any(getattr(settings, name) in (None, "") for name in REQUIRED_SETTINGS):
        return None
    return {
        "slug": _slug(settings.tenant_name),
        "display_name": settings.tenant_name,
        "timezone": _validated_timezone(settings.tenant_timezone),
        "business_hours": DEFAULT_BUSINESS_HOURS,
        "services": _validated_services(DEFAULT_SERVICES),
        "price_list": DEFAULT_PRICE_LIST,
        "transfer_number": settings.tenant_transfer_number,
        "emergency_transfer_number": settings.tenant_emergency_transfer_number,
        "calendar_id": settings.google_calendar_id,
        "crm_owner_id": None,
        "phone_number_e164": settings.tenant_phone_number,
        "vapi_phone_number_id": settings.vapi_phone_number_id,
        "booking_window_days": settings.tenant_booking_window_days,
        "slot_minutes": settings.tenant_slot_minutes,
        "booking_buffer_minutes": 0,
    }


def _validated_timezone(name: str) -> str:
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as error:
        raise ValueError(f"tenant timezone must be an IANA zone name, got {name!r}") from error
    return name


def _validated_services(services: list[dict[str, Any]]) -> list[dict[str, Any]]:
    for service in services:
        if set(service) != {"code", "label", "minutes"}:
            raise ValueError(f"service entries must be code/label/minutes, got {service!r}")
        if not isinstance(service["minutes"], int) or service["minutes"] <= 0:
            raise ValueError(f"service minutes must be a positive integer, got {service!r}")
    return services


def _slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "tenant"