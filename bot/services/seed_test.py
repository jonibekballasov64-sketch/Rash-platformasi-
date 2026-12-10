"""Tayyor testni (bot/seed_data/*.txt) bazaga avtomatik kiritish.

Bot ishga tushganda `seed_all()` chaqiriladi. Fayl /yangitest formatida yozilgan
(⁉️ savollar, 🔷 variantlar, ✅ javob, ⚠️ izoh, ‼️ILMIY/BADIIY/GAZAL ... ‼️ matnlar)
va xuddi shu parser (question_parser.py) bilan o'qiladi.

Xavfsizlik:
  - Bir xil nomli test bazada bor bo'lsa, QAYTA KIRITILMAYDI (idempotent).
  - Xatolik bo'lsa bot to'xtamaydi — faqat logga yoziladi.
  - O'chirish uchun Railway'da SEED_TESTS=0 o'zgaruvchisini qo'ying.
"""
from __future__ import annotations

import logging
import os
import re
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
from bot.services import question_parser as qp
from bot.utils.codes import generate_test_code

logger = logging.getLogger(__name__)

SEED_DIR = Path(__file__).resolve().parent.parent / "seed_data"

# (fayl nomi, test nomi, turi, davomiyligi daqiqada)
SEEDS = [
    ("diagnostika_1.txt", "1-diagnostika (Rash. Nargiza Olimovna)", TestType.ONLY_44, 120),
]

_PASS = "‼️"
_PASSAGE_MARKER = re.compile(r"^\s*‼️\s*(ILMIY|BADIIY|GAZAL)\s*$", re.IGNORECASE)


def _passage_type_for_order(n: int) -> str | None:
    if 18 <= n <= 22:
        return "ilmiy"
    if 23 <= n <= 27:
        return "badiiy"
    if 28 <= n <= 32:
        return "gazal"
    return None


def parse_full_text(text: str) -> tuple[dict[int, dict], dict[str, str]]:
    """To'liq matnni savollar va passage'larga ajratadi. Xato bo'lsa ValueError."""
    lines = text.replace("\r\n", "\n").split("\n")
    n = len(lines)
    questions: dict[int, dict] = {}
    passages: dict[str, str] = {}
    errors: list[str] = []
    i = 0
    while i < n:
        line = lines[i]
        if not line.strip():
            i += 1
            continue

        m = _PASSAGE_MARKER.match(line)
        if m:
            ptype = m.group(1).lower()
            close = next((k for k in range(i + 1, n) if lines[k].strip() == _PASS), None)
            if close is None:
                raise ValueError(f"{ptype} matni ‼️ bilan yopilmagan")
            passages[ptype] = "\n".join(lines[i + 1:close]).strip()
            i = close + 1
            continue

        order_no = qp.question_order_no(line)
        if order_no is None:
            errors.append(f"Tushunarsiz qator: {line[:60]!r}")
            i += 1
            continue

        j = i + 1
        while j < n:
            if lines[j].strip() == _PASS or _PASSAGE_MARKER.match(lines[j]):
                break
            nxt = qp.question_order_no(lines[j])
            if nxt is not None and not (order_no in (33, 34, 35) and nxt in (33, 34, 35)):
                break
            j += 1

        try:
            kind, p = qp.classify_and_parse_block(lines[i:j])
        except qp.ParseError as e:
            raise ValueError(f"{order_no}-savol: {e}") from e

        if kind == "matching":
            for qn in p.order_nos:
                questions[qn] = dict(
                    order_no=qn, question_type=QuestionType.MATCHING, text=p.texts[qn],
                    options=p.options, correct_option=p.correct[qn], explanation=p.explanation,
                )
        elif kind == "single":
            questions[p.order_no] = dict(
                order_no=p.order_no, question_type=QuestionType.SINGLE_CHOICE, text=p.text,
                options=p.options, correct_option=p.correct_option, explanation=p.explanation,
                passage_type=_passage_type_for_order(p.order_no),
            )
        elif kind == "short":
            questions[p.order_no] = dict(
                order_no=p.order_no, question_type=QuestionType.SHORT_ANSWER, text=p.text,
                accepted_answers=p.accepted_answers, explanation=p.explanation,
            )
        else:  # twopart
            questions[p.order_no] = dict(
                order_no=p.order_no, question_type=QuestionType.TWO_PART_SHORT, text=p.text,
                part_a_text=p.part_a_text, accepted_answers=p.part_a_answers,
                explanation=p.part_a_explanation, part_b_text=p.part_b_text,
                part_b_accepted_answers=p.part_b_answers, part_b_explanation=p.part_b_explanation,
            )
        i = j

    missing = [k for k in range(1, 45) if k not in questions]
    if missing:
        raise ValueError(f"Yetishmayotgan savollar: {missing}")
    if set(passages) != {"ilmiy", "badiiy", "gazal"}:
        raise ValueError(f"Matnlar to'liq emas: {sorted(passages)}")
    if errors:
        logger.warning("Seed: e'tiborsiz qoldirilgan qatorlar: %s", errors)
    return questions, passages


async def _get_or_create_admin(session, telegram_id: int) -> AdminUser:
    res = await session.execute(select(AdminUser).where(AdminUser.telegram_id == telegram_id))
    admin = res.scalar_one_or_none()
    if admin is None:
        admin = AdminUser(telegram_id=telegram_id, full_name="")
        session.add(admin)
        await session.flush()
    return admin


async def _seed_one(filename: str, title: str, test_type: TestType, minutes: int, admin_id: int) -> str | None:
    """Testni kiritadi va kodini qaytaradi. Allaqachon bor bo'lsa None."""
    async with get_session() as session:
        exists = await session.execute(select(Test.id).where(Test.title == title))
        if exists.first() is not None:
            logger.info("Seed: %r allaqachon bor — o'tkazib yuborildi.", title)
            return None

    text = (SEED_DIR / filename).read_text(encoding="utf-8")
    questions, passages = parse_full_text(text)

    async with get_session() as session:
        admin = await _get_or_create_admin(session, admin_id)
        # Kod takrorlanmasligi uchun
        code = generate_test_code()
        while (await session.execute(select(Test.id).where(Test.code == code))).first() is not None:
            code = generate_test_code()

        test = Test(
            code=code, title=title, test_type=test_type, status=TestStatus.READY,
            duration_minutes=minutes, essay_topic=None, created_by=admin,
        )
        session.add(test)
        await session.flush()

        rows: dict[str, Passage] = {}
        for ptype in ("ilmiy", "badiiy", "gazal"):
            row = Passage(test_id=test.id, passage_type=PassageType(ptype), text=passages[ptype])
            session.add(row)
            rows[ptype] = row
        await session.flush()

        for no in sorted(questions):
            q = questions[no]
            pr = rows.get(q.get("passage_type")) if q.get("passage_type") else None
            session.add(Question(
                test_id=test.id, order_no=q["order_no"], question_type=q["question_type"],
                passage_id=pr.id if pr else None, text=q["text"], options=q.get("options"),
                correct_option=q.get("correct_option"), accepted_answers=q.get("accepted_answers"),
                part_a_text=q.get("part_a_text"), part_b_text=q.get("part_b_text"),
                part_b_accepted_answers=q.get("part_b_accepted_answers"),
                part_b_explanation=q.get("part_b_explanation"), explanation=q.get("explanation"),
            ))
        await session.commit()
    logger.info("Seed: %r kiritildi, kod: %s", title, code)
    return code


async def seed_all(bot=None) -> None:
    """main.py'dan init_db() dan keyin chaqiriladi. Hech qachon botni to'xtatmaydi."""
    if os.getenv("SEED_TESTS", "1") == "0":
        return
    admin_ids = settings.admin_id_list
    if not admin_ids:
        logger.warning("Seed: ADMIN_IDS bo'sh — test kiritilmadi.")
        return
    for filename, title, test_type, minutes in SEEDS:
        try:
            code = await _seed_one(filename, title, test_type, minutes, admin_ids[0])
        except Exception:
            logger.exception("Seed xatosi (%s)", filename)
            continue
        if code and bot is not None:
            try:
                await bot.send_message(
                    admin_ids[0],
                    f"✅ «{title}» testi avtomatik kiritildi.\n\nTest kodi: <code>{code}</code>",
                    parse_mode="HTML",
                )
            except Exception:
                logger.warning("Seed: adminga xabar yuborib bo'lmadi (kod: %s)", code)
