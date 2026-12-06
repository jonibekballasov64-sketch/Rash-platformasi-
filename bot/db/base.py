from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from bot.config import settings
from bot.db.models import Base

engine = create_async_engine(settings.database_url, echo=False, pool_pre_ping=True)
SessionLocal = async_sessionmaker(engine, expire_on_commit=False)


async def init_db() -> None:
    """Jadvallarni yaratadi (birinchi ishga tushirishda). Kelajakda o'zgarishlar
    uchun Alembic migratsiyalariga o'tish tavsiya etiladi."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        # create_all faqat YO'Q jadvallarni yaratadi, mavjud jadvalga yangi
        # ustun QO'SHMAYDI — shu sabab avval yaratilgan "attempts" jadvaliga
        # keyinroq qo'shilgan ustunlar (masalan published_at) uchun qo'lda,
        # lekin xavfsiz (bir necha marta ishga tushsa ham xato bermaydigan)
        # ALTER TABLE bajariladi.
        await conn.execute(
            text("ALTER TABLE attempts ADD COLUMN IF NOT EXISTS published_at TIMESTAMPTZ")
        )
        # Esse baholashning yangi batafsil (12 bandlik xatolar + ogohlantirish)
        # tahlilini saqlash uchun keyinroq qo'shilgan ustunlar
        await conn.execute(
            text("ALTER TABLE essay_responses ADD COLUMN IF NOT EXISTS band_errors JSONB")
        )
        await conn.execute(
            text("ALTER TABLE essay_responses ADD COLUMN IF NOT EXISTS warnings JSONB")
        )
        # 40-44 (ikki qismli) savollarning A-qismi o'z savol matni uchun
        # keyinroq qo'shilgan ustun (avval faqat B-qism matni saqlanardi,
        # A-qismi umuman ko'rinmas edi)
        await conn.execute(
            text("ALTER TABLE questions ADD COLUMN IF NOT EXISTS part_a_text TEXT")
        )
        # Uzilib qolgan testni davom ettirish uchun (oxirgi signal vaqti va ekran raqami)
        await conn.execute(
            text("ALTER TABLE attempts ADD COLUMN IF NOT EXISTS paused_at TIMESTAMPTZ")
        )
        await conn.execute(
            text("ALTER TABLE attempts ADD COLUMN IF NOT EXISTS pause_reason VARCHAR(64)")
        )
        await conn.execute(
            text("ALTER TABLE attempts ADD COLUMN IF NOT EXISTS last_seen_at TIMESTAMPTZ")
        )
        await conn.execute(
            text("ALTER TABLE attempts ADD COLUMN IF NOT EXISTS last_index INTEGER DEFAULT 0")
        )
        # To'g'ri javoblar soni endi 44 ballik (40-44 da har qism 0.5) — Float
        await conn.execute(
            text("ALTER TABLE attempts ALTER COLUMN raw_correct_count TYPE DOUBLE PRECISION")
        )


@asynccontextmanager
async def get_session() -> AsyncIterator[AsyncSession]:
    async with SessionLocal() as session:
        yield session
