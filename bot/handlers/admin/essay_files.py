"""Admin uchun esselarni jamlash va tashqarida tekshirilgan ballarni qaytarish.

/esse_fayl — esseli testdagi esselarni 30 tadan bo'lib .txt fayllar qilib beradi
             (tartib raqami, ism-familiya, username, esse matni).
/esse_ball — tekshirilgan natijalarni («#1180 | Ism | 18/24») o'qib, ballarni
             hisob-kitobga yozadi (avval ko'rsatib, tasdiqlatib)."""
from __future__ import annotations

import asyncio
import datetime as dt
import html
import re
import unicodedata

from aiogram import Bot, F, Router
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import BufferedInputFile, CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from bot.config import settings
from bot.db.base import get_session
from bot.db.models import Attempt, AttemptStatus, EssayResponse, Test, TestType
from bot.services.scoring import convert_essay_24_to_75

router = Router(name="admin_essay_files")
CHUNK = 30


class EssayScores(StatesGroup):
    waiting = State()
    confirming = State()


def _is_admin(user_id: int) -> bool:
    return user_id in settings.admin_id_list


def _name(a: Attempt) -> str:
    return unicodedata.normalize("NFKC", a.learner.full_name) if a.learner and a.learner.full_name else "Noma'lum"


async def _load(test_id: int, only_unscored: bool) -> tuple[Test, list[Attempt]]:
    async with get_session() as session:
        test = (await session.execute(select(Test).where(Test.id == test_id))).scalar_one()
        rows = (
            await session.execute(
                select(Attempt)
                .join(EssayResponse, EssayResponse.attempt_id == Attempt.id)
                .where(Attempt.test_id == test_id, Attempt.status != AttemptStatus.IN_PROGRESS)
                .options(selectinload(Attempt.learner), selectinload(Attempt.essay))
                .order_by(Attempt.id)
            )
        ).scalars().all()
    items = [a for a in rows if a.essay and (a.essay.text or "").strip()]
    if only_unscored:
        items = [a for a in items if a.essay_score_75 is None]
    return test, items


async def _usernames(bot: Bot, ids: set[int]) -> dict[int, str]:
    sem = asyncio.Semaphore(5)
    out: dict[int, str] = {}

    async def one(tg_id: int) -> None:
        async with sem:
            try:
                chat = await bot.get_chat(tg_id)
                if chat.username:
                    out[tg_id] = "@" + chat.username
            except Exception:
                pass  # username yo'q yoki botni bloklagan

    await asyncio.gather(*[one(i) for i in ids])
    return out


def build_essay_files(test: Test, items: list[Attempt], usernames: dict[int, str]) -> list[tuple[str, str]]:
    files: list[tuple[str, str]] = []
    total = len(items)
    parts = (total + CHUNK - 1) // CHUNK
    for p in range(parts):
        chunk = items[p * CHUNK:(p + 1) * CHUNK]
        start = p * CHUNK + 1
        out = [
            f"{test.title} ({test.code})",
            f"{p + 1}-fayl / {parts} ta. Esselar: {start}–{start + len(chunk) - 1}, jami {total} ta",
            "",
            f"ESSE MAVZUSI: {test.essay_topic or '-'}",
            "",
            "Natijalar oxirida har bir esse uchun bitta qatordan, aynan shu ko'rinishda yozilsin:",
            "#raqam | Ism Familiya | ball/24",
            "Masalan: #0 | Ali Valiyev | 18/24",
        ]
        for i, a in enumerate(chunk, start):
            text = a.essay.text.strip()
            tg = a.learner.telegram_id if a.learner else None
            out += [
                "",
                "=" * 40,
                f"{i}) #{a.id} | {_name(a)}",
                f"Username: {usernames.get(tg, 'yo‘q')} | Telegram ID: {tg or '-'}",
                f"So'zlar soni: {len(text.split())}",
                "-" * 40,
                text,
            ]
        files.append((f"{test.code}_esse_{p + 1}.txt", "\n".join(out) + "\n"))
    return files


async def _choice(test_id: int) -> tuple[str, InlineKeyboardMarkup]:
    test, items = await _load(test_id, False)
    unscored = sum(1 for a in items if a.essay_score_75 is None)
    rows = []
    if unscored:
        rows.append([InlineKeyboardButton(text=f"📥 Baholanmaganlarni jamlash ({unscored})", callback_data=f"essfile:{test_id}:new")])
    if items:
        rows.append([InlineKeyboardButton(text=f"📚 Hammasini jamlash ({len(items)})", callback_data=f"essfile:{test_id}:all")])
    rows.append([InlineKeyboardButton(text="✍️ Tekshirilgan ballarni kiritish", callback_data="essscore")])
    text = (
        f"📝 <b>{html.escape(test.title)}</b> (<code>{test.code}</code>)\n"
        f"Esse yozganlar: {len(items)} ta, baholanmagan: {unscored} ta.\n"
        f"Fayllar {CHUNK} tadan bo'linadi."
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(Command("esse_fayl"))
async def cmd_essay_files(message: Message, state: FSMContext) -> None:
    if not _is_admin(message.from_user.id):
        return
    await state.clear()
    async with get_session() as session:
        tests = (
            await session.execute(
                select(Test).where(Test.test_type == TestType.WITH_ESSAY).order_by(Test.created_at.desc()).limit(20)
            )
        ).scalars().all()
    if not tests:
        await message.answer("Esseli test yo'q.")
        return
    await message.answer(
        "Qaysi testning esselarini jamlay?",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=f"{t.code} — {t.title}"[:60], callback_data=f"esstest:{t.id}")] for t in tests]
        ),
    )


@router.callback_query(F.data.startswith("esstest:"))
async def on_essay_test(callback: CallbackQuery) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer()
        return
    text, kb = await _choice(int(callback.data.split(":")[1]))
    await callback.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data.startswith("essfile:"))
async def on_essay_file(callback: CallbackQuery, bot: Bot) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer()
        return
    _, test_id, mode = callback.data.split(":")
    await callback.answer("Jamlanyapti...")
    test, items = await _load(int(test_id), mode == "new")
    if not items:
        await callback.message.answer("Jamlanadigan esse yo'q.")
        return
    names = await _usernames(bot, {a.learner.telegram_id for a in items if a.learner})
    files = build_essay_files(test, items, names)
    for i, (fname, content) in enumerate(files):
        n = min(CHUNK, len(items) - i * CHUNK)
        await bot.send_document(
            callback.from_user.id,
            BufferedInputFile(content.encode("utf-8-sig"), filename=fname),
            caption=f"📝 {i + 1}-fayl / {len(files)} — {n} ta esse",
        )
        await asyncio.sleep(0.4)
    await bot.send_message(
        callback.from_user.id,
        f"✅ {len(items)} ta esse, {len(files)} ta fayl.\n\nTekshirib bo'lgach, ballarni shu tugma yoki /esse_ball orqali kiriting.",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="✍️ Tekshirilgan ballarni kiritish", callback_data="essscore")]]
        ),
    )


# --- Ballarni qaytarib kiritish ------------------------------------------- #

_ID = re.compile(r"#\s*(\d+)")
_OF = re.compile(r"(\d+(?:[.,]\d+)?)\s*/\s*(24|75)\b")
_NUM = re.compile(r"\d+(?:[.,]\d+)?")


def parse_scores(text: str) -> tuple[dict[int, tuple[float | None, float]], list[str]]:
    """{urinish: (24 ballik yoki None, 75 ballik)} va tushunilmagan qatorlar."""
    found: dict[int, tuple[float | None, float]] = {}
    bad: list[str] = []
    for line in text.replace("\ufeff", "").splitlines():
        m = _ID.search(line)
        if not m:
            continue
        rest = line[m.end():]
        of = {k: float(v.replace(",", ".")) for v, k in _OF.findall(rest)}
        if "24" in of and 0 <= of["24"] <= 24:
            s24 = round(of["24"] * 2) / 2
            found[int(m[1])] = (s24, float(convert_essay_24_to_75(s24)))
        elif "75" in of and 0 <= of["75"] <= 75:
            found[int(m[1])] = (None, of["75"])
        else:
            nums = _NUM.findall(rest)
            v = float(nums[-1].replace(",", ".")) if nums and not of else None
            # Yolg'iz son faqat 24 dan katta bo'lsa aniq: 75 ballik. Aks holda noaniq.
            if v is not None and 24 < v <= 75:
                found[int(m[1])] = (None, v)
            else:
                bad.append(line.strip()[:80])
    return found, bad


async def _ask_scores(message: Message, state: FSMContext) -> None:
    await state.set_state(EssayScores.waiting)
    await message.answer(
        "Tekshirilgan natijalarni matn yoki .txt fayl qilib yuboring. Har qatorda bitta odam:\n\n"
        "<code>#1180 | Ism Familiya | 18/24</code>\n\n"
        "75 ballik bo'lsa: <code>#1180 | Ism Familiya | 63/75</code>\nBekor qilish: /bekor",
        parse_mode="HTML",
    )


@router.message(Command("esse_ball"))
async def cmd_scores(message: Message, state: FSMContext) -> None:
    if _is_admin(message.from_user.id):
        await _ask_scores(message, state)


@router.callback_query(F.data == "essscore")
async def cb_scores(callback: CallbackQuery, state: FSMContext) -> None:
    if _is_admin(callback.from_user.id):
        await _ask_scores(callback.message, state)
    await callback.answer()


@router.message(StateFilter(EssayScores.waiting, EssayScores.confirming), Command("bekor"))
async def cancel_scores(message: Message, state: FSMContext) -> None:
    await state.clear()
    await message.answer("Bekor qilindi.")


@router.message(StateFilter(EssayScores.waiting, EssayScores.confirming), F.document | (F.text & ~F.text.startswith("/")))
async def on_scores(message: Message, state: FSMContext, bot: Bot) -> None:
    if message.document:
        if not (message.document.file_name or "").lower().endswith(".txt") or (message.document.file_size or 0) > 2_000_000:
            await message.answer("Faqat .txt fayl yuboring yoki natijalarni matn qilib tashlang.")
            return
        buf = await bot.download(message.document)
        text = buf.read().decode("utf-8", errors="replace")
    else:
        text = message.text
    found, bad = parse_scores(text)
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Attempt)
                .join(Test, Test.id == Attempt.test_id)
                .where(Attempt.id.in_(list(found) or [-1]), Test.test_type == TestType.WITH_ESSAY)
                .options(selectinload(Attempt.learner))
            )
        ).scalars().all()
    ok = [a for a in rows if a.published_at is None]
    locked = [a for a in rows if a.published_at is not None]
    missing = sorted(set(found) - {a.id for a in rows})
    if not ok:
        await message.answer(
            "❌ Kiritiladigan ball topilmadi. Har qator <code>#raqam | Ism | 18/24</code> ko'rinishida bo'lsin.",
            parse_mode="HTML",
        )
        return
    lines = []
    for a in sorted(ok, key=lambda x: x.id):
        s24, s75 = found[a.id]
        old = f" (avvalgi: {a.essay_score_75:g})" if a.essay_score_75 is not None else ""
        lines.append(f"#{a.id} {html.escape(_name(a))}: {f'{s24:g}/24 → ' if s24 is not None else ''}{s75:g}/75{old}")
    tail = []
    if locked:
        tail.append(f"🔒 Natijasi e'lon qilingan, tegilmaydi: {len(locked)} ta")
    if missing:
        tail.append("❓ Topilmadi: " + ", ".join(f"#{i}" for i in missing[:20]))
    if bad:
        tail.append("⚠️ Tushunilmadi:\n" + "\n".join(html.escape(b) for b in bad[:10]))
    await state.set_state(EssayScores.confirming)
    await state.update_data(scores={str(a.id): found[a.id] for a in ok})
    for i in range(0, len(lines), 40):
        await message.answer("\n".join(lines[i:i + 40]), parse_mode="HTML")
    await message.answer(
        f"Jami {len(ok)} ta ball kiritiladi.\n" + "\n".join(tail),
        parse_mode="HTML",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text=f"✅ Saqlash ({len(ok)})", callback_data="esssave")]]
        ),
    )


@router.callback_query(F.data == "esssave")
async def on_save(callback: CallbackQuery, state: FSMContext) -> None:
    if not _is_admin(callback.from_user.id):
        await callback.answer()
        return
    scores = (await state.get_data()).get("scores") or {}
    await state.clear()
    if not scores:
        await callback.answer("Ballarni qaytadan yuboring: /esse_ball", show_alert=True)
        return
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Attempt).where(Attempt.id.in_([int(i) for i in scores])).options(selectinload(Attempt.essay))
            )
        ).scalars().all()
        n = 0
        for a in rows:
            if a.published_at is not None:
                continue
            s24, s75 = scores[str(a.id)]
            a.essay_score_75 = s75
            if a.essay is not None:
                a.essay.total_score_24 = s24
                a.essay.converted_score_75 = s75
                a.essay.scored_at = dt.datetime.utcnow()
            n += 1
        tests = {a.test_id for a in rows}
        await session.commit()
    await callback.answer("Saqlandi")
    await callback.message.answer(
        f"✅ {n} ta esse bali hisob-kitobga qo'shildi.\nEndi natijalarni e'lon qilsangiz bo'ladi:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="📋 Testni ochish", callback_data=f"test:{t}")] for t in tests]
        ),
    )
