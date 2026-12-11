"""Async database plumbing shared by the service, Alembic and the tests."""

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import Depends
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from voice_booking.config import Settings, get_settings


class Base(DeclarativeBase):
    pass


def create_engine(database_url: str) -> AsyncEngine:
    return create_async_engine(database_url, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


class Database:
    def __init__(self, engine: AsyncEngine) -> None:
        self.engine = engine
        self.sessions = create_session_factory(engine)

    @classmethod
    def from_url(cls, database_url: str) -> Database:
        return cls(create_engine(database_url))

    def session(self) -> AsyncSession:
        return self.sessions()

    async def dispose(self) -> None:
        await self.engine.dispose()


SettingsDep = Annotated[Settings, Depends(get_settings, scope="lifespan")]


async def database_scope(settings: SettingsDep) -> AsyncIterator[Database | None]:
    """A database is optional so health checks and offline tooling still start."""
    if not settings.database_url:
        yield None
        return
    database = Database.from_url(settings.database_url)
    try:
        yield database
    finally:
        await database.dispose()


DatabaseDep = Annotated[Database | None, Depends(database_scope, scope="lifespan")]