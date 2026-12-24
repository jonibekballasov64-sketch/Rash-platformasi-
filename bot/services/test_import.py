"""pending_tests/*.json fayllarini ishga tushganda avtomatik bazaga yuklaydi.

Har bir fayl bitta testni tasvirlaydi (kod, nom, turi, matnlar, savollar).
Idempotent: shu kodli test bazada bor bo'lsa, qayta yuklanmaydi (o'quvchilar
natijalari va test holatiga tegilmaydi)."""
from __future__ import annotations

import json
import logging
from pathlib import Path

from sqlalchemy import select

from bot.config import settings
from bot.db.base import get_session
from bot.db.models import (
    AdminUser,
    Passage,
    PassageType,
    Question,
    QuestionType,
    Test,
    TestStatus,
    TestType,
)

logger = logging.getLogger(__name__)

PENDING_DIR = Path(__file__).resolve().parent.parent.parent / "pending_tests"


async def import_pending_tests() -> None:
    if not PENDING_DIR.is_dir():
        return
    files = sorted(PENDING_DIR.glob("*.json"))
    if not files:
        return
    admin_ids = settings.admin_id_list
    if not admin_ids:
        logger.warning("AUTO-IMPORT: ADMIN_IDS bo'sh, testlar yuklanmadi")
        return

    for path in files:
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
            await _import_one(spec, admin_ids[0])
        except Exception:
            logger.exception("AUTO-IMPORT: %s yuklanmadi", path.name)


async def _import_one(spec: dict, admin_telegram_id: int) -> None:
    code = spec["code"]
    async with get_session() as session:
        existing = (await session.execute(select(Test).where(Test.code == code))).scalar_one_or_none()
        if existing is not None:
            # Bir martalik tuzatish: davomiylik hali eski qiymatda bo'lsa yangilanadi
            # (admin panelda o'zgartirilgan bo'lsa tegilmaydi).
            old_dur = spec.get("fix_duration_from")
            if old_dur and existing.duration_minutes == old_dur:
                existing.duration_minutes = spec["duration_minutes"]
                await session.commit()
                logger.info("AUTO-IMPORT: %s davomiyligi %s -> %s", code, old_dur, spec["duration_minutes"])
            # Bir martalik nom tuzatish: nom hali eskicha bo'lsa yangilanadi.
            old_title = spec.get("fix_title_from")
            if old_title and existing.title == old_title:
                existing.title = spec["title"]
                await session.commit()
                logger.info("AUTO-IMPORT: %s nomi yangilandi", code)
            # Bir martalik esse mavzusi tuzatish: mavzu hali eskicha bo'lsa yangilanadi.
            old_topic = spec.get("fix_essay_topic_from")
            if old_topic and existing.essay_topic == old_topic:
                existing.essay_topic = spec["essay_topic"]
                await session.commit()
                logger.info("AUTO-IMPORT: %s esse mavzusi yangilandi", code)
            # Bir martalik savol tuzatishlari: bazadagi matn hali eskicha bo'lsa yangilanadi.
            for fx in spec.get("question_fixes", []):
                row = (await session.execute(
                    select(Question).where(Question.test_id == existing.id, Question.order_no == fx["order_no"])
                )).scalar_one_or_none()
                if row is not None and row.text == fx["from_text"]:
                    for key, val in fx["fix"].items():
                        setattr(row, key, val)
                    await session.commit()
                    logger.info("AUTO-IMPORT: %s %s-savol yangilandi", code, fx["order_no"])
            # Test bor — tahrirlar endi admin paneldan (/admin) qilinadi, shuning
            # uchun JSON bilan qayta yozilmaydi.
            logger.info("AUTO-IMPORT: %s allaqachon bor, o'tkazib yuborildi", code)
            return

        res = await session.execute(
            select(AdminUser).where(AdminUser.telegram_id == admin_telegram_id)
        )
        admin = res.scalar_one_or_none()
        if admin is None:
            admin = AdminUser(telegram_id=admin_telegram_id, full_name="")
            session.add(admin)
            await session.flush()

        test_type = TestType(spec.get("test_type", "only_44"))
        test = Test(
            code=code,
            title=spec.get("title", ""),
            test_type=test_type,
            status=TestStatus.READY,
            duration_minutes=int(spec.get("duration_minutes", 120)),
            essay_topic=spec.get("essay_topic"),
            created_by=admin,
        )
        session.add(test)
        await session.flush()

        passages: dict[str, Passage] = {}
        for ptype, text in spec.get("passages", {}).items():
            row = Passage(test_id=test.id, passage_type=PassageType(ptype), text=text)
            session.add(row)
            passages[ptype] = row
        await session.flush()

        for q in spec["questions"]:
            passage = passages.get(q.get("passage_type")) if q.get("passage_type") else None
            session.add(
                Question(
                    test_id=test.id,
                    order_no=q["order_no"],
                    question_type=QuestionType(q["question_type"]),
                    passage_id=passage.id if passage else None,
                    text=q["text"],
                    options=q.get("options"),
                    correct_option=q.get("correct_option"),
                    accepted_answers=q.get("accepted_answers"),
                    part_a_text=q.get("part_a_text"),
                    part_b_text=q.get("part_b_text"),
                    part_b_accepted_answers=q.get("part_b_accepted_answers"),
                    part_b_explanation=q.get("part_b_explanation"),
                    explanation=q.get("explanation"),
                )
            )
        await session.commit()
    logger.info("AUTO-IMPORT: %s kodli test yuklandi (%d savol)", code, len(spec["questions"]))
