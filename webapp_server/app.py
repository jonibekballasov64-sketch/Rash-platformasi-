"""O'quvchi test ishlaydigan Web App uchun yengil backend (FastAPI).

Bu Telegram bot'dan ALOHIDA jarayon sifatida ishga tushadi (Railway'da
alohida service sifatida deploy qilinadi):
    uvicorn webapp_server.app:app --host 0.0.0.0 --port $PORT

Vazifasi:
  - GET  /api/attempt/{attempt_id}          -> shu urinishga tegishli test
        tuzilishini (savollar, variantlar, passage'lar) TO'G'RI JAVOBLARSIZ
        qaytaradi, taymer uchun deadline bilan birga.
  - POST /api/attempt/{attempt_id}/answer   -> bitta savolga javobni saqlaydi
        va to'g'ri/xato ekanligini (faqat serverda) belgilaydi.
  - POST /api/attempt/{attempt_id}/essay    -> 2-tur uchun esse matnini
        saqlaydi (yakunlashda AI tekshiradi).
  - POST /api/attempt/{attempt_id}/finish   -> urinishni yakunlaydi, xom
        natijani (necha/44) qaytaradi. Rasch bali va daraja BU YERDA
        HISOBLANMAYDI — admin "Natijalarni yuborish"ni bosganda hisoblanadi
        (services/results.py).
  - GET  /api/attempt/{attempt_id}/review   -> yakunlangach javob/izohlarni
        ko'rish uchun to'liq ma'lumot (✅/⚠️ bilan).
  - POST /api/pause-attempt/{attempt_id}    -> test sessiyasini pause qilish
        (internet uzildi, app yopildi, va h.k.)
  - static/ -> webapp/ papkasidagi HTML/CSS/JS fayllarni xizmat qiladi.

DIQQAT: bu MVP darajasidagi ilova. Aniq vizual talablar (33-35 uchun
sariq-qiya fon, so'z birikmalari uchun ko'k ramka va h.k.) `webapp/style.css`
faylida CSS class'lar sifatida belgilangan — dizaynni yanada silliqlashtirish
kerak bo'lsa shu joyni boyitish kifoya, backend struktura o'zgarmaydi.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import logging
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import selectinload

from bot.config import settings
from bot.db.base import get_session
from bot.db.models import (
    Answer,
    Attempt,
    AttemptStatus,
    Category,
    EssayResponse,
    LearnerUser,
    Question,
    QuestionType,
    Test,
    TestStatus,
    TestType,
)
from bot.services.essay import NotConfiguredError, format_evaluation_messages, grade_essay
from bot.services.scoring import MIN_ESSAY_WORDS
from bot.services.session import (
    apply_resume,
    find_resumable_attempt,
    pause_attempt,
    touch_attempt,
)

MAX_ATTEMPTS = 1  # har bir o'quvchi testni faqat bir marta topshiradi

logger = logging.getLogger(__name__)

app = FastAPI(title="Milliy Sertifikat Test WebApp API")
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"]
)

WEBAPP_DIR = Path(__file__).resolve().parent.parent / "webapp"
if WEBAPP_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEBAPP_DIR)), name="static")


@app.get("/test")
async def serve_test_page() -> FileResponse:
    return FileResponse(str(WEBAPP_DIR / "index.html"), headers=_NO_CACHE)


# Telegram WebView sahifani keshlab qo'yib, eski dizaynni ko'rsatib yubormasligi uchun
_NO_CACHE = {"Cache-Control": "no-store, max-age=0"}


@app.get("/admin")
async def serve_admin_page() -> FileResponse:
    return FileResponse(str(WEBAPP_DIR / "admin.html"), headers=_NO_CACHE)


@app.get("/register")
async def serve_register_page() -> FileResponse:
    return FileResponse(str(WEBAPP_DIR / "register.html"), headers=_NO_CACHE)


@app.get("/review")
async def serve_review_page() -> FileResponse:
    return FileResponse(str(WEBAPP_DIR / "review.html"), headers=_NO_CACHE)


# --------------------------------------------------------------------------- #
# Pydantic sxemalar
# --------------------------------------------------------------------------- #

class AnswerIn(BaseModel):
    question_id: int
    sub_part: str | None = None  # "A" yoki "B" (faqat 40-44 uchun)
    given_answer: str


class EssayIn(BaseModel):
    text: str


class FinishIn(BaseModel):
    # only_44 (1-tur) testlarda AI tekshiruvi yo'q — agar tashqarida
    # tekshirilgan qo'shimcha/insho bali bo'lsa, talabgor shu yerda o'zi
    # kiritishi mumkin (bo'sh qoldirsa, admin keyinroq /testlarim orqali
    # qo'lda kiritadi).
    manual_score: float | None = None


class RegisterIn(BaseModel):
    init_data: str
    full_name: str = ""
    test_code: str
    category: str = ""
    # True bo'lsa: yangi urinish ochilmaydi, uzilib qolgan testni davom ettiradi
    resume: bool = False


class HeartbeatIn(BaseModel):
    index: int | None = None


class PauseAttemptIn(BaseModel):
    reason: str = "network"  # "network", "browser_close", "tab_hidden"


# --------------------------------------------------------------------------- #
# Telegram WebApp initData'ni tekshirish (ro'yxatdan o'tish uchun) — chatda
# hech narsa so'ralmasdan, to'g'ridan-to'g'ri WebApp ichida ism/kod/toifa
# olinganda, foydalanuvchi ID'sini Telegram tomonidan imzolangan holda
# ishonchli tekshirish shart (aks holda telegram_id'ni soxtalashtirish mumkin
# bo'lardi). Rasmiy algoritm:
# https://core.telegram.org/bots/webapps#validating-data-received-via-the-web-app
# --------------------------------------------------------------------------- #

def _verify_init_data(init_data: str) -> dict[str, Any]:
    try:
        pairs = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        raise HTTPException(401, "Noto'g'ri ma'lumot (init_data)")

    received_hash = pairs.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Tekshiruv ma'lumoti topilmadi")

    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", settings.bot_token.encode(), hashlib.sha256).digest()
    computed_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(computed_hash, received_hash):
        raise HTTPException(401, "Ma'lumot tasdiqlanmadi. Botni Telegram ichida qaytadan oching.")

    import json as _json

    user_raw = pairs.get("user")
    if not user_raw:
        raise HTTPException(401, "Foydalanuvchi ma'lumoti topilmadi")
    return _json.loads(user_raw)


CATEGORY_LABELS = {
    "filolog": "Filolog o'qituvchisi",
    "boshlangich": "Boshlang'ich o'qituvchisi",
    "abituriyent_asosiy": "Abituriyent (asosiy blok)",
    "abituriyent_majburiy": "Abituriyent (majburiy blok)",
}


async def _send_telegram_message(
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_markup: dict[str, Any] | None = None,
) -> None:
    """Bot'ning o'zi (aiogram) emas, to'g'ridan-to'g'ri Telegram HTTP API orqali
    xabar yuboradi — webapp_server alohida jarayon bo'lgani uchun aiogram Bot
    obyektiga ega emas. Yuborilmasa ham (bloklangan, chat topilmadi va h.k.)
    testni yakunlash jarayoni to'xtamasligi kerak, shu sabab chaqiruvchi joyda
    har doim try/except bilan o'raladi."""
    url = f"https://api.telegram.org/bot{settings.bot_token}/sendMessage"
    payload: dict[str, Any] = {"chat_id": chat_id, "text": text}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(url, json=payload)
        resp.raise_for_status()


async def _is_group_member(user_id: int) -> bool:
    url = f"https://api.telegram.org/bot{settings.bot_token}/getChatMember"
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            resp = await client.get(
                url, params={"chat_id": settings.allowed_group_id, "user_id": user_id}
            )
        data = resp.json()
    except Exception:
        return False
    if not data.get("ok"):
        return False
    status = data["result"].get("status")
    return status not in ("left", "kicked")


def _naive_utc(value: dt.datetime) -> dt.datetime:
    """DB'dan timezone-aware yoki naive qaytishidan qat'i nazar, taqqoslash
    uchun har doim naive (tzinfo'siz) UTC datetime qaytaradi. Buning aksi
    (naive va aware datetime'larni to'g'ridan-to'g'ri solishtirish) Python'da
    TypeError beradi va bu /finish endpointida 500 xatolikka olib kelishi
    mumkin edi."""
    if value.tzinfo is not None:
        return value.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return value


# Har xil apostrof belgilari (o', oʻ, o’, o‘, o`, o´ ...) — hammasi bitta "'" ga keltiriladi
_APOSTROPHE_RE = re.compile("[‘’ʻʼʹ`´′＇]")
_PUNCT_RE = re.compile(r"[.,;:!?\"()\[\]«»“”\-–—]+")


def _norm_answer(text: str | None) -> str:
    """Javobni solishtirish uchun normallashtiradi: Unicode, apostrof variantlari,
    katta-kichik harf, ortiqcha bo'shliq va tinish belgilari e'tiborga olinmaydi."""
    s = unicodedata.normalize("NFKC", text or "")
    s = _APOSTROPHE_RE.sub("'", s)
    s = _PUNCT_RE.sub(" ", s.casefold())
    return re.sub(r"\s+", " ", s).strip()


def _answer_key(text: str | None) -> str:
    """Apostrofsiz shakl: o'g'il == ogil == oʻgʻil."""
    return _norm_answer(text).replace("'", "")


_QUOTE_VARIANTS = str.maketrans(
    {"«": '"', "»": '"', "“": '"', "”": '"', "„": '"', "-": "–", "—": "–", "−": "–"}
)


def _punct_only_key(text: str | None) -> str:
    """Faqat tinish belgilaridan iborat javoblar uchun kalit (bo'shliqlar,
    tire va qo'shtirnoq variantlari e'tiborga olinmaydi)."""
    s = unicodedata.normalize("NFKC", text or "")
    s = re.sub(r"\s+", "", s)
    return s.translate(_QUOTE_VARIANTS)


def _matches_any(given: str, accepted: list[str] | None) -> bool:
    g_norm, g_key = _norm_answer(given), _answer_key(given)
    if not g_norm:
        # Javob faqat tinish belgilaridan iborat bo'lishi mumkin (masalan
        # "“ , – , ” , – ."): bunda belgilar ketma-ketligi solishtiriladi.
        g_punct = _punct_only_key(given)
        if not g_punct:
            return False
        return any(
            not _norm_answer(a) and _punct_only_key(a) == g_punct for a in (accepted or [])
        )
    for a in accepted or []:
        if g_norm == _norm_answer(a) or (g_key and g_key == _answer_key(a)):
            return True
    return False


def _check_answer(question: Question, sub_part: str | None, given: str) -> bool:
    if question.question_type in (QuestionType.SINGLE_CHOICE, QuestionType.MATCHING):
        return given.strip().upper() == (question.correct_option or "").strip().upper()

    if question.question_type == QuestionType.SHORT_ANSWER:
        return _matches_any(given, question.accepted_answers)

    if question.question_type == QuestionType.TWO_PART_SHORT:
        if sub_part == "A":
            return _matches_any(given, question.accepted_answers)
        return _matches_any(given, question.part_b_accepted_answers)

    return False


# --------------------------------------------------------------------------- #
# Endpointlar
# --------------------------------------------------------------------------- #

@app.post("/api/register")
async def register(payload: RegisterIn) -> dict[str, Any]:
    """Ism-familiya / test kodi / toifani WebApp ichida qabul qilib, Attempt
    yaratadi — bot chatida hech qanday savol-javob bo'lmaydi.

    Har bir o'quvchi testni FAQAT BIR MARTA topshiradi. Agar urinish
    boshlangan-u, tugallanmagan bo'lsa (to'satdan chiqib ketgan), shu kod bilan
    qayta kirganda yangi urinish emas, o'sha urinish DAVOM ETTIRILADI (vaqt va
    savol uzilgan joyidan)."""
    tg_user = _verify_init_data(payload.init_data)
    telegram_id = tg_user.get("id")
    if telegram_id is None:
        raise HTTPException(401, "Foydalanuvchi ID topilmadi")

    if not await _is_group_member(telegram_id):
        raise HTTPException(
            403, "Botdan foydalanish uchun avval belgilangan guruhga a'zo bo'lishingiz kerak."
        )

    code = payload.test_code.strip().upper()

    async with get_session() as session:
        test_result = await session.execute(select(Test).where(Test.code == code))
        test = test_result.scalar_one_or_none()

        if test is None or test.status == TestStatus.DRAFT:
            raise HTTPException(404, "Bunday kod bilan test topilmadi. Qaytadan kiriting.")

        learner_result = await session.execute(
            select(LearnerUser).where(LearnerUser.telegram_id == telegram_id)
        )
        learner = learner_result.scalar_one_or_none()

        # --- Davom ettirish: tugallanmagan urinish bo'lsa, shuni tiklaymiz ---
        resumable = None
        if learner is not None:
            resumable = await find_resumable_attempt(session, test.id, learner.id)
        is_admin = telegram_id in settings.admin_id_list
        if resumable is not None and (payload.resume or not is_admin):
            remaining = await apply_resume(session, resumable)
            return {
                "attempt_id": resumable.id,
                "resumed": True,
                "attempt_number": resumable.attempt_number,
                "duration_minutes": test.duration_minutes,
                "remaining_seconds": max(0, remaining),
            }
        if payload.resume:
            raise HTTPException(
                404, "Bu kod bo'yicha davom ettiriladigan test topilmadi (u yakunlangan bo'lishi mumkin)."
            )

        if test.status == TestStatus.CLOSED:
            raise HTTPException(400, "Bu test yopilgan, endi urinish qabul qilinmaydi.")

        # Ba'zi telefon klaviaturalari "chiroyli shrift" (stilize Unicode)
        # belgilarini qo'yadi (masalan 𝑵𝑨𝑹𝑮𝑰𝒁𝑨 𝑶𝑳𝑰𝑴𝑶𝑽𝑵𝑨) — bular bazada,
        # eksportda va admin xabarlarida chiroyli chiqmaydi. NFKC normalizatsiya
        # ularni oddiy lotin/kirill harflariga aylantiradi.
        full_name = unicodedata.normalize("NFKC", payload.full_name).strip()
        if len(full_name) < 3:
            raise HTTPException(400, "Iltimos, to'liq ism-familiyangizni kiriting.")

        try:
            category = Category(payload.category)
        except ValueError:
            raise HTTPException(400, "Noto'g'ri toifa tanlandi.")

        if learner is None:
            learner = LearnerUser(telegram_id=telegram_id, full_name=full_name)
            session.add(learner)
            await session.flush()
        else:
            learner.full_name = full_name

        count_result = await session.execute(
            select(func.count(Attempt.id)).where(
                Attempt.test_id == test.id, Attempt.learner_id == learner.id
            )
        )
        attempts_so_far = count_result.scalar_one()

        if not is_admin and attempts_so_far >= MAX_ATTEMPTS:
            raise HTTPException(
                400, "Siz bu testni allaqachon topshirgansiz. Testni faqat bir marta topshirish mumkin."
            )

        attempt_number = attempts_so_far + 1
        now = dt.datetime.utcnow()
        attempt = Attempt(
            test_id=test.id,
            learner_id=learner.id,
            category=category,
            attempt_number=attempt_number,
            counts_for_rasch=(attempt_number == 1),
            status=AttemptStatus.IN_PROGRESS,
            started_at=now,
            deadline_at=now + dt.timedelta(minutes=test.duration_minutes),
            last_seen_at=now,
            last_index=0,
        )
        session.add(attempt)
        await session.commit()
        await session.refresh(attempt)

        return {
            "attempt_id": attempt.id,
            "resumed": False,
            "attempt_number": attempt_number,
            "duration_minutes": test.duration_minutes,
        }


@app.get("/api/attempt/{attempt_id}")
async def get_attempt(attempt_id: int) -> dict[str, Any]:
    async with get_session() as session:
        result = await session.execute(
            select(Attempt)
            .where(Attempt.id == attempt_id)
            .options(
                selectinload(Attempt.test).selectinload(Test.questions).selectinload(Question.passage),
                selectinload(Attempt.answers),
                selectinload(Attempt.essay),
            )
        )
        attempt = result.scalar_one_or_none()
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")

        test = attempt.test
        saved_answers = {
            f"{a.question_id}:{a.sub_part or ''}": a.given_answer
            for a in attempt.answers
            if a.given_answer
        }
        questions_payload = []
        for q in sorted(test.questions, key=lambda x: x.order_no):
            item: dict[str, Any] = {
                "id": q.id,
                "order_no": q.order_no,
                "type": q.question_type.value,
                "text": q.text,
            }
            if q.passage is not None:
                item["passage"] = {"type": q.passage.passage_type.value, "text": q.passage.text}
            if q.question_type in (QuestionType.SINGLE_CHOICE, QuestionType.MATCHING):
                item["options"] = q.options
            if q.question_type == QuestionType.TWO_PART_SHORT:
                item["part_a_text"] = q.part_a_text
                item["part_b_text"] = q.part_b_text
            questions_payload.append(item)

        return {
            "attempt_id": attempt.id,
            "test_type": test.test_type.value,
            "deadline_at": attempt.deadline_at.isoformat(),
            "essay_topic": test.essay_topic,
            "essay_min_words": MIN_ESSAY_WORDS,
            "status": attempt.status.value,
            "last_index": attempt.last_index or 0,
            "essay_text": (attempt.essay.text if attempt.essay else "") or "",
            "answers": saved_answers,
            "questions": questions_payload,
        }


@app.post("/api/attempt/{attempt_id}/answer")
async def submit_answer(attempt_id: int, payload: AnswerIn) -> dict[str, Any]:
    async with get_session() as session:
        attempt_result = await session.execute(select(Attempt).where(Attempt.id == attempt_id))
        attempt = attempt_result.scalar_one_or_none()
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            raise HTTPException(400, "Bu urinish allaqachon yakunlangan")
        if dt.datetime.utcnow() > _naive_utc(attempt.deadline_at):
            raise HTTPException(400, "Vaqt tugagan")

        question_result = await session.execute(select(Question).where(Question.id == payload.question_id))
        question = question_result.scalar_one_or_none()
        if question is None:
            raise HTTPException(404, "Savol topilmadi")

        is_correct = _check_answer(question, payload.sub_part, payload.given_answer)

        existing_result = await session.execute(
            select(Answer).where(
                Answer.attempt_id == attempt_id,
                Answer.question_id == payload.question_id,
                Answer.sub_part == payload.sub_part,
            )
        )
        answer = existing_result.scalar_one_or_none()
        if answer is None:
            answer = Answer(
                attempt_id=attempt_id,
                question_id=payload.question_id,
                sub_part=payload.sub_part,
            )
            session.add(answer)
        answer.given_answer = payload.given_answer
        answer.is_correct = is_correct

        await session.commit()
        return {"saved": True}


@app.post("/api/attempt/{attempt_id}/essay")
async def submit_essay_draft(attempt_id: int, payload: EssayIn) -> dict[str, Any]:
    """Esse matnini (hali yakunlanmagan holatda ham) saqlab boradi, shunda
    vaqt tugab avto-yakunlansa ham yozilgan matn yo'qolmaydi."""
    async with get_session() as session:
        attempt_result = await session.execute(select(Attempt).where(Attempt.id == attempt_id))
        attempt = attempt_result.scalar_one_or_none()
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")

        essay_result = await session.execute(select(EssayResponse).where(EssayResponse.attempt_id == attempt_id))
        essay = essay_result.scalar_one_or_none()
        if essay is None:
            essay = EssayResponse(attempt_id=attempt_id, text="", word_count=0)
            session.add(essay)
        essay.text = payload.text
        essay.word_count = len([w for w in payload.text.split() if w.strip()])
        await session.commit()
        return {"saved": True, "word_count": essay.word_count}


@app.post("/api/attempt/{attempt_id}/finish")
async def finish_attempt(attempt_id: int, payload: FinishIn = FinishIn()) -> dict[str, Any]:
    async with get_session() as session:
        try:
            result = await session.execute(
                select(Attempt)
                .where(Attempt.id == attempt_id)
                .options(
                    selectinload(Attempt.answers),
                    selectinload(Attempt.essay),
                    selectinload(Attempt.test),
                    selectinload(Attempt.learner),
                )
            )
            attempt = result.scalar_one_or_none()
            if attempt is None:
                raise HTTPException(404, "Urinish topilmadi")
            if attempt.status == AttemptStatus.FINISHED:
                return {"already_finished": True}

            # Vaqt tugagan ko'rinsa ham, o'quvchi aloqasiz/yig'ilgan holatda
            # bo'lgan bo'lishi mumkin (soat oynada yurib ketgan). Uzilgan vaqt
            # qaytariladi; hali vaqt qolsa — yakunlamaymiz, o'quvchi davom etadi.
            if (
                attempt.status == AttemptStatus.IN_PROGRESS
                and dt.datetime.utcnow() > _naive_utc(attempt.deadline_at)
            ):
                remaining = await apply_resume(session, attempt)
                if remaining > 0:
                    return {"resumed": True, "remaining_seconds": remaining}

            was_expired = dt.datetime.utcnow() > _naive_utc(attempt.deadline_at)

            attempt.status = AttemptStatus.EXPIRED if was_expired else AttemptStatus.FINISHED
            attempt.finished_at = dt.datetime.utcnow()

            # Ikki qismli savol (40-44) A va B qismlari 0.5 balldan: jami 44 ball
            raw_correct = sum((0.5 if a.sub_part else 1.0) for a in attempt.answers if a.is_correct)
            attempt.raw_correct_count = raw_correct

            essay_score_75 = None
            essay_score_24 = None
            essay_ai_problem: str | None = None
            essay_text_for_dm: str | None = None
            essay_detail_messages: list[str] = []
            if attempt.test.test_type == TestType.WITH_ESSAY:
                essay_text = attempt.essay.text if attempt.essay else ""
                try:
                    grade_result = await grade_essay(essay_text, attempt.test.essay_topic or "")
                    if attempt.essay is None:
                        attempt.essay = EssayResponse(attempt_id=attempt.id, text=essay_text, word_count=0)
                        session.add(attempt.essay)
                    attempt.essay.word_count = len([w for w in essay_text.split() if w.strip()])
                    attempt.essay.criteria_scores = grade_result.criteria_scores
                    attempt.essay.total_score_24 = grade_result.total_score_24
                    attempt.essay.converted_score_75 = grade_result.converted_score_75
                    attempt.essay.auto_reject_reason = grade_result.auto_reject_reason
                    attempt.essay.ai_feedback = grade_result.feedback
                    attempt.essay.band_errors = grade_result.band_errors
                    attempt.essay.warnings = grade_result.warnings
                    attempt.essay.scored_at = dt.datetime.utcnow()
                    essay_score_75 = grade_result.converted_score_75
                    essay_score_24 = grade_result.total_score_24
                    attempt.essay_score_75 = essay_score_75
                    essay_text_for_dm = essay_text
                    essay_detail_messages = format_evaluation_messages(grade_result)
                except NotConfiguredError:
                    # AI hali ulanmagan (ANTHROPIC_API_KEY shu webapp_server
                    # servisida sozlanmagan) — esse matni saqlanadi, ball
                    # keyinroq admin tomonidan qo'lda ham kiritilishi mumkin.
                    # DIQQAT: webapp_server bot'dan ALOHIDA Railway servisi,
                    # shu sabab ANTHROPIC_API_KEY'ni shu servisning o'zida ham
                    # (Variables bo'limida) alohida qo'yish kerak.
                    essay_ai_problem = (
                        "⚠️ ANTHROPIC_API_KEY webapp servisida sozlanmagan — esse avtomatik "
                        "tekshirilmadi. Railway'da 'affectionate-elegance' (webapp) "
                        "servisining Variables bo'limiga ANTHROPIC_API_KEY qo'shing, "
                        "hozircha ball pastdagi \"✍️ ball kiritish\" tugmasi orqali "
                        "qo'lda kiritilsin."
                    )
                except Exception:
                    # Claude vaqtincha ishlamasa (400/429/500 va h.k.) ham
                    # o'quvchi testni yakunlay olishi kerak — esse bali
                    # keyinroq admin tomonidan qayta hisoblanishi mumkin.
                    logger.exception(
                        "Esse AI baholashda xato (attempt_id=%s), test baribir yakunlanadi",
                        attempt_id,
                    )
                    essay_ai_problem = (
                        "⚠️ Esse AI tekshiruvida xatolik yuz berdi (Claude javob bermadi). "
                        "Ball pastdagi \"✍️ ball kiritish\" tugmasi orqali qo'lda kiritilsin."
                    )
            elif attempt.test.test_type == TestType.ONLY_44 and payload.manual_score is not None:
                # 1-tur (ONLY_44) testda AI tekshiruvi yo'q — talabgor shu
                # yerda o'zi kiritgan qo'shimcha/insho balini saqlaymiz.
                # Kiritmagan bo'lsa (None), admin keyinroq /testlarim orqali
                # qo'lda kiritadi.
                essay_score_75 = max(0.0, min(75.0, payload.manual_score))
                attempt.essay_score_75 = essay_score_75

            await session.commit()

            # --- Bot chatiga xabar: o'ziga (talabgorga) va barcha adminlarga ---
            # Bu yerda hali yakuniy ball/daraja YO'Q (u admin "Natijalarni
            # yuborish"ni bosganda hisoblanadi) — faqat "yakunlandi" xabari va
            # xom natija (necha/44, esse bali agar tayyor bo'lsa) yuboriladi.
            learner_name = (
                unicodedata.normalize("NFKC", attempt.learner.full_name)
                if attempt.learner and attempt.learner.full_name
                else "Noma'lum"
            )
            category_label = CATEGORY_LABELS.get(attempt.category.value, attempt.category.value)
            expired_note = " (vaqt tugab avto-yakunlandi)" if was_expired else ""

            essay_line = ""
            if essay_score_75 is not None:
                if essay_score_24 is not None:
                    essay_line = f"Esse bali: {essay_score_24}/24 ({essay_score_75}/75)\n"
                else:
                    essay_line = f"Esse/qo'shimcha bali: {essay_score_75}/75\n"

            student_text = (
                f"✅ Test yakunlandi{expired_note}!\n\n"
                f"44 tadan: {raw_correct}/44\n"
                + essay_line
                + "\nYakuniy ball va daraja test yakunlangach EMAS, ustoz natijalarni "
                "e'lon qilganda shu botga xabar bo'lib keladi."
            )

            review_keyboard = None
            if settings.webapp_base_url:
                review_keyboard = {
                    "inline_keyboard": [
                        [
                            {
                                "text": "📊 Javoblar va tahlilni ko'rish",
                                "web_app": {
                                    "url": f"{settings.webapp_base_url}/review?attempt_id={attempt.id}"
                                },
                            }
                        ]
                    ]
                }

            if attempt.learner is not None:
                try:
                    await _send_telegram_message(
                        attempt.learner.telegram_id, student_text, reply_markup=review_keyboard
                    )
                except Exception:
                    logger.exception(
                        "Talabgorga yakunlash xabarini yuborishda xato (attempt_id=%s)", attempt_id
                    )

                # Esse (2-tur) AI tomonidan muvaffaqiyatli tekshirilgan bo'lsa —
                # talabgorning shaxsiy xabariga o'zi yozgan esse matnini va AI'ning
                # 12 bandlik batafsil tahlilini (har band bali + aniq xatolar +
                # ogohlantirish + umumiy izoh) alohida xabar(lar) qilib yuboramiz.
                if essay_text_for_dm and essay_detail_messages:
                    try:
                        await _send_telegram_message(
                            attempt.learner.telegram_id,
                            "📝 Sizning esse matningiz:\n\n" + essay_text_for_dm,
                        )
                    except Exception:
                        logger.exception(
                            "Talabgorga esse matnini yuborishda xato (attempt_id=%s)", attempt_id
                        )
                    for msg_text in essay_detail_messages:
                        try:
                            await _send_telegram_message(
                                attempt.learner.telegram_id, msg_text, parse_mode="HTML"
                            )
                        except Exception:
                            logger.exception(
                                "Talabgorga esse batafsil tahlilini yuborishda xato (attempt_id=%s)",
                                attempt_id,
                            )

            if essay_score_75 is not None and essay_score_24 is not None:
                admin_essay_line = f"{essay_score_24}/24 ({essay_score_75}/75)"
            elif essay_score_75 is not None:
                admin_essay_line = f"{essay_score_75}/75"
            else:
                admin_essay_line = "-"

            admin_text = (
                f"📥 <b>Yangi natija</b>\n\n"
                f"Talabgor: {learner_name}\n"
                f"Toifa: {category_label}\n"
                f"Test kodi: {attempt.test.code}\n"
                f"44 tadan: {raw_correct}/44\n"
                f"Esse bali: {admin_essay_line}\n"
                f"Urinish: {attempt.attempt_number}-marta{expired_note}"
                + (f"\n\n{essay_ai_problem}" if essay_ai_problem else "")
            )

            # Esse AI tekshiruvida xatolik bo'lsa, FAQAT adminga (talabgorga
            # emas) "Esseni qayta tekshirish" tugmasi ham qo'shiladi — esse
            # matni bazada saqlanib qoladi (yo'qolmaydi), admin shu tugmani
            # bosib qayta AI orqali baholatishi mumkin (bot/handlers/admin/
            # my_tests.py -> on_retry_essay).
            admin_keyboard = review_keyboard
            if essay_ai_problem:
                retry_button = {
                    "text": "🔄 Esseni qayta tekshirish",
                    "callback_data": f"retryessay:{attempt.id}",
                }
                base_rows = review_keyboard["inline_keyboard"] if review_keyboard else []
                admin_keyboard = {"inline_keyboard": base_rows + [[retry_button]]}

            for admin_id in settings.admin_id_list:
                try:
                    await _send_telegram_message(
                        admin_id, admin_text, parse_mode="HTML", reply_markup=admin_keyboard
                    )
                except Exception:
                    logger.exception(
                        "Adminga (%s) yakunlash xabarini yuborishda xato (attempt_id=%s)",
                        admin_id,
                        attempt_id,
                    )

            return {
                "status": attempt.status.value,
                "raw_correct_count": raw_correct,
                "total_questions": 44,
                "essay_score_75": essay_score_75,
                "essay_score_24": essay_score_24,
                "note": "Daraja va yakuniy ball test yakunlangach EMAS, admin natijalarni e'lon qilganda chiqadi.",
            }
        except HTTPException:
            raise
        except Exception:
            logger.exception("finish_attempt xatosi (attempt_id=%s)", attempt_id)
            raise HTTPException(
                500,
                f"Ichki xatolik yuz berdi (attempt_id={attempt_id}). Admin bilan bog'laning, "
                "Railway loglarida batafsili xato ko'rsatilgan.",
            )


@app.get("/api/attempt/{attempt_id}/review")
async def review_attempt(attempt_id: int) -> dict[str, Any]:
    async with get_session() as session:
        result = await session.execute(
            select(Attempt)
            .where(Attempt.id == attempt_id)
            .options(
                selectinload(Attempt.answers),
                selectinload(Attempt.essay),
                selectinload(Attempt.test)
                .selectinload(Test.questions)
                .selectinload(Question.passage),
            )
        )
        attempt = result.scalar_one_or_none()
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")
        if attempt.status == AttemptStatus.IN_PROGRESS:
            raise HTTPException(400, "Test hali yakunlanmagan")

        # Javob berilgan/berilmaganidan qat'i nazar TEST ICHIDAGI BARCHA
        # savollarni ko'rsatish uchun (attempt.answers'da faqat javob
        # berilganlar bor — shu sabab avval faqat javob berilganlar
        # ko'rinib, javob belgilanmagan savollar butunlay yashirin qolgan
        # edi), avval (question_id, sub_part) -> Answer lug'atini quramiz.
        answers_by_key = {(a.question_id, a.sub_part): a for a in attempt.answers}

        items = []
        for q in sorted(attempt.test.questions, key=lambda x: x.order_no):
            sub_parts = ["A", "B"] if q.question_type == QuestionType.TWO_PART_SHORT else [None]
            for sub_part in sub_parts:
                a = answers_by_key.get((q.id, sub_part))
                explanation = q.explanation
                correct_answer_display = q.correct_option
                question_text = q.text
                if q.question_type == QuestionType.TWO_PART_SHORT and sub_part == "B":
                    explanation = q.part_b_explanation
                    correct_answer_display = ", ".join(q.part_b_accepted_answers or []) or None
                    question_text = (q.text + "\n\n" + (q.part_b_text or "")).strip()
                elif q.question_type == QuestionType.TWO_PART_SHORT and sub_part == "A":
                    correct_answer_display = ", ".join(q.accepted_answers or []) or None
                    question_text = (q.text + "\n\n" + (q.part_a_text or "")).strip()
                elif q.question_type == QuestionType.SHORT_ANSWER:
                    correct_answer_display = ", ".join(q.accepted_answers or []) or None
                items.append(
                    {
                        "order_no": q.order_no,
                        "sub_part": sub_part,
                        "type": q.question_type.value,
                        "question_text": question_text,
                        # 18-22 (ilmiy), 23-27 (badiiy), 28-32 (g'azal) savollari
                        # o'zi tegishli bo'lgan matnga (passage) bog'liq — tahlil
                        # qilib qayta o'qish uchun review sahifasida ham shu matn
                        # ko'rinishi kerak (avval bu maydon umuman yuborilmagan
                        # edi, shu sabab ilmiy/badiiy/g'azal matni review'da
                        # butunlay ko'rinmas edi).
                        "passage": (
                            {"type": q.passage.passage_type.value, "text": q.passage.text}
                            if q.passage is not None
                            else None
                        ),
                        "options": q.options,
                        "given_answer": a.given_answer if a else None,
                        "correct_option": q.correct_option,
                        "correct_answer_display": correct_answer_display,
                        "is_correct": a.is_correct if a else False,
                        "explanation": explanation,
                    }
                )

        return {
            "final_score": attempt.final_score,
            "final_grade": attempt.final_grade,
            "rasch_score_75": attempt.rasch_score_75,
            "essay_score_75": attempt.essay_score_75,
            "essay_score_24": attempt.essay.total_score_24 if attempt.essay else None,
            "items": items,
        }


# ✅ YANGI ENDPOINTLAR: Session pause/resume
# ============================================================================


@app.post("/api/pause-attempt/{attempt_id}")
async def pause_test_attempt(attempt_id: int, request: Request) -> dict[str, Any]:
    """Oyna yopilayotganda (pagehide) brauzer yuboradigan signal. sendBeacon
    tanasi har xil ko'rinishda kelishi mumkin, shuning uchun uni qat'iy
    o'qimaymiz — faqat "chiqib ketdi" vaqtini belgilaymiz."""
    reason = "app_closed"
    try:
        body = await request.json()
        reason = str(body.get("reason", reason))[:64]
    except Exception:
        pass
    async with get_session() as session:
        result = await pause_attempt(session, attempt_id, reason)
    return {"success": result.success, "message": result.message}


@app.post("/api/attempt/{attempt_id}/resume")
async def attempt_resume(attempt_id: int) -> dict[str, Any]:
    """Oyna ichida aloqa uzilib qaytganda / Telegram yig'ilib ochilganda
    chaqiriladi: uzilgan vaqt deadline'ga qo'shiladi, yangi deadline qaytadi."""
    async with get_session() as session:
        result = await session.execute(select(Attempt).where(Attempt.id == attempt_id))
        attempt = result.scalar_one_or_none()
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            return {"status": attempt.status.value}
        remaining = await apply_resume(session, attempt)
        return {"status": "in_progress", "remaining_seconds": max(0, remaining)}


@app.post("/api/attempt/{attempt_id}/heartbeat")
async def attempt_heartbeat(attempt_id: int, payload: HeartbeatIn) -> dict[str, Any]:
    """WebApp har ~10 soniyada "tirik"ligini va qaysi ekrandaligini yuboradi."""
    async with get_session() as session:
        result = await session.execute(select(Attempt).where(Attempt.id == attempt_id))
        attempt = result.scalar_one_or_none()
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")
        if attempt.status != AttemptStatus.IN_PROGRESS:
            return {"ok": False, "status": attempt.status.value}
        remaining = await touch_attempt(session, attempt, payload.index)
        return {"ok": True, "remaining_seconds": max(0, remaining)}


@app.get("/api/attempt/{attempt_id}/check-pause")
async def check_pause_status(attempt_id: int) -> dict[str, Any]:
    """Pauzalangan test'ni tekshirish uchun — resumable bo'lsa true qaytaradi."""
    async with get_session() as session:
        result = await session.execute(
            select(Attempt).where(Attempt.id == attempt_id)
        )
        attempt = result.scalar_one_or_none()
        
        if attempt is None:
            raise HTTPException(404, "Urinish topilmadi")
        
        is_paused = attempt.paused_at is not None
        remaining_seconds = None
        
        if is_paused and attempt.status == AttemptStatus.IN_PROGRESS:
            time_remaining = attempt.deadline_at - attempt.paused_at
            remaining_seconds = int(time_remaining.total_seconds())
        
        return {
            "is_paused": is_paused,
            "pause_reason": attempt.pause_reason,
            "remaining_seconds": remaining_seconds,
}


# Admin paneli API (webapp_server/admin.py) — _verify_init_data yuqorida aniqlangandan keyin ulanadi

async def _regrade_unscored_essays() -> None:
    """Esse AI xato bergani uchun baholanmay qolgan esselarni (matn bor, scored_at yo'q)
    yangidan baholaydi. Idempotent: faqat baholanmaganlarni oladi, shuning uchun
    qayta ishga tushsa ham ikki marta baholamaydi."""
    import asyncio

    await asyncio.sleep(20)  # server to'liq ko'tarilsin
    try:
        async with get_session() as session:
            res = await session.execute(
                select(Attempt.id)
                .join(Test, Test.id == Attempt.test_id)
                .join(EssayResponse, EssayResponse.attempt_id == Attempt.id)
                .where(
                    Test.test_type == TestType.WITH_ESSAY,
                    # 2026-12-24: AI kaliti yaroqsiz bo'lib qolgani uchun shu kundan
                    # boshlab baholanmay qolgan esselar ham olinadi.
                    or_(Test.code == "D9K2LM", Attempt.finished_at >= dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc)),
                    Attempt.status != AttemptStatus.IN_PROGRESS,
                    Attempt.essay_score_75.is_(None),  # qo'lda ball qo'yilganiga tegilmaydi
                    EssayResponse.scored_at.is_(None),
                    func.length(func.trim(EssayResponse.text)) > 0,
                )
                .order_by(Attempt.id)
            )
            ids = [r[0] for r in res.all()]
    except Exception:
        logger.exception("REGRADE: ro'yxatni olishda xato")
        return
    if not ids:
        return
    logger.info("REGRADE: %s ta baholanmagan esse topildi", len(ids))
    ok = fail = 0
    sem = asyncio.Semaphore(4)  # bir vaqtda 4 ta esse

    async def _send_retry(chat_id: int, text: str, parse_mode: str | None = None) -> None:
        for i in range(3):
            try:
                await _send_telegram_message(chat_id, text, parse_mode=parse_mode)
                return
            except Exception:
                if i == 2:
                    raise
                await asyncio.sleep(3)

    async def _one(aid: int) -> bool:
        async with sem:
            try:
                async with get_session() as session:
                    a = (
                        await session.execute(
                            select(Attempt)
                            .where(Attempt.id == aid)
                            .options(
                                selectinload(Attempt.essay),
                                selectinload(Attempt.test),
                                selectinload(Attempt.learner),
                            )
                        )
                    ).scalar_one_or_none()
                    if a is None or a.essay is None or a.essay.scored_at is not None:
                        return True
                    text = a.essay.text
                    g = await grade_essay(text, a.test.essay_topic or "")
                    a.essay.word_count = len([w for w in text.split() if w.strip()])
                    a.essay.criteria_scores = g.criteria_scores
                    a.essay.total_score_24 = g.total_score_24
                    a.essay.converted_score_75 = g.converted_score_75
                    a.essay.auto_reject_reason = g.auto_reject_reason
                    a.essay.ai_feedback = g.feedback
                    a.essay.band_errors = g.band_errors
                    a.essay.warnings = g.warnings
                    a.essay.scored_at = dt.datetime.utcnow()
                    a.essay_score_75 = g.converted_score_75
                    tg_id = a.learner.telegram_id if a.learner else None
                    await session.commit()
                if tg_id is not None:
                    try:
                        await _send_retry(tg_id, "📝 Esse tekshiruvi yakunlandi. Batafsil tahlil:")
                        for m in format_evaluation_messages(g):
                            await _send_retry(tg_id, m, parse_mode="HTML")
                    except Exception:
                        logger.exception("REGRADE: talabgorga yuborishda xato (attempt_id=%s)", aid)
                return True
            except httpx.HTTPStatusError as e:
                logger.exception("REGRADE: attempt_id=%s baholanmadi", aid)
                if e.response.status_code in (400, 401, 402, 403):
                    blocked.append(e.response.status_code)
                return False
            except Exception:
                logger.exception("REGRADE: attempt_id=%s baholanmadi", aid)
                return False

    # Avval bitta esse sinovdan o'tkaziladi: kalit yoki balans muammosi bo'lsa,
    # qolganlariga behuda so'rov yuborilmaydi.
    blocked: list[int] = []
    first_ok = await _one(ids[0])
    if blocked:
        logger.error("REGRADE: to'xtatildi, Claude %s qaytardi", blocked[0])
        for admin_id in settings.admin_id_list:
            try:
                await _send_telegram_message(
                    admin_id,
                    f"⚠️ {len(ids)} ta esse baholanmagan. AI ishlamayapti (xato {blocked[0]}): "
                    "Railway'da webapp servisidagi ANTHROPIC_API_KEY yoki Anthropic balansini tekshiring. "
                    "Kalit almashsa, qayta tekshirish o'zi boshlanadi.",
                )
            except Exception:
                pass
        return
    results = [first_ok] + list(await asyncio.gather(*[_one(i) for i in ids[1:]]))
    ok = sum(1 for r in results if r)
    fail = len(results) - ok
    logger.info("REGRADE: tugadi — muvaffaqiyatli %s, xato %s", ok, fail)
    for admin_id in settings.admin_id_list:
        try:
            await _send_telegram_message(
                admin_id,
                f"✅ Esselar qayta tekshirildi: {ok} ta baholandi"
                + (f", {fail} tasi xato berdi (qayta ishga tushganda yana uriniladi)" if fail else "")
                + ".\nEndi «🔄 Natijalarni yangilash va yuborish» tugmasini bosing.",
            )
        except Exception:
            pass


@app.on_event("startup")
async def _start_regrade() -> None:
    import asyncio

    asyncio.create_task(_regrade_unscored_essays())

from webapp_server.admin import router as _admin_router  # noqa: E402

app.include_router(_admin_router)
