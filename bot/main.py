"""Bot kirish nuqtasi. Railway'da `python -m bot.main` orqali ishga tushadi
(Procfile / railway.json shunga sozlangan)."""
from __future__ import annotations

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot.config import settings
from bot.db.base import init_db
from bot.handlers.admin.create_test import router as admin_create_test_router
from bot.handlers.admin.essay_files import router as admin_essay_files_router
from bot.handlers.admin.edit_test import router as admin_edit_test_router
from bot.handlers.admin.my_tests import router as admin_my_tests_router
from bot.handlers.student.start import router as student_start_router
from bot.services.score_import import import_pending_scores
from bot.services.seed_test import seed_all
from bot.services.test_import import import_pending_tests

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def main() -> None:
    await init_db()
    await import_pending_tests()
    await import_pending_scores()

    bot = Bot(token=settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher(storage=MemoryStorage())

    await seed_all(bot)  # tayyor testlarni (bot/seed_data) bazaga kiritadi

    dp.include_router(admin_essay_files_router)
    dp.include_router(admin_create_test_router)
    dp.include_router(admin_edit_test_router)
    dp.include_router(admin_my_tests_router)
    dp.include_router(student_start_router)

    logger.info("Bot ishga tushdi (polling).")
    await bot.delete_webhook(drop_pending_updates=True)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
