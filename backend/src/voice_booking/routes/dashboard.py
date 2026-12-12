"""Four read-only JSON endpoints; the operator token is enforced once for the whole router."""

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from voice_booking import dashboard
from voice_booking.db import DatabaseDep, SettingsDep

router = APIRouter(dependencies=[Depends(dashboard.require_operator)])


@router.get("/api/dashboard/summary")
async def summary(settings: SettingsDep, database: DatabaseDep) -> dict[str, Any]:
    async with _session(database) as session:
        return await dashboard.build_summary(session, settings, now_utc=datetime.now(UTC))


@router.get("/api/dashboard/calls")
async def calls(
    database: DatabaseDep,
    limit: dashboard.PageLimit = dashboard.DEFAULT_PAGE,
    offset: dashboard.PageOffset = 0,
) -> dict[str, Any]:
    async with _session(database) as session:
        return await dashboard.list_calls(session, limit=limit, offset=offset)


@router.get("/api/dashboard/callbacks")
async def callbacks(
    database: DatabaseDep,
    limit: dashboard.PageLimit = dashboard.DEFAULT_PAGE,
    offset: dashboard.PageOffset = 0,
) -> dict[str, Any]:
    async with _session(database) as session:
        return await dashboard.list_callbacks(session, limit=limit, offset=offset)


@router.get("/api/dashboard/alerts")
async def alerts(
    database: DatabaseDep,
    limit: dashboard.PageLimit = dashboard.DEFAULT_PAGE,
    offset: dashboard.PageOffset = 0,
) -> dict[str, Any]:
    async with _session(database) as session:
        return await dashboard.list_alerts(session, limit=limit, offset=offset)


def _session(database: Any) -> Any:
    if database is None:
        raise HTTPException(status_code=503, detail="database is not configured")
    return database.session()