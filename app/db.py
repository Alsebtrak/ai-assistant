from collections.abc import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from app.config import settings


class Base(DeclarativeBase):
    pass


engine = create_async_engine(settings.database_url, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


MIGRATIONS = (
    # Колонки, добавленные после первого выпуска: create_all их не добавляет.
    "ALTER TABLE health_profiles ADD COLUMN IF NOT EXISTS goal_weight_kg double precision",
    "ALTER TABLE meal_logs ADD COLUMN IF NOT EXISTS confirmed boolean NOT NULL DEFAULT true",
    "ALTER TABLE plant_states ADD COLUMN IF NOT EXISTS last_check_at date",
    "ALTER TABLE plant_states ADD COLUMN IF NOT EXISTS photo_requested_at date",
    "ALTER TABLE plant_states ADD COLUMN IF NOT EXISTS current_photo_key varchar(512)",
)


async def init_db() -> None:
    from app import models  # noqa: F401  (register tables)

    async with engine.begin() as conn:
        await conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm"))
        await conn.run_sync(Base.metadata.create_all)
        for statement in MIGRATIONS:
            await conn.execute(text(statement))


async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
