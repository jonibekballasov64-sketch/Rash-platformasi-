"""Esse (yozma ish)ni tekshirish xizmati — to'g'ridan-to'g'ri OpenAI API orqali.

Oqim:
  1. Oddiy (kod bilan tekshiriladigan) shartlar — AI'ga umuman yuborilmaydi:
       - yozilmagan / bo'sh -> 0 ball
       - 100 so'zdan kam -> 2 ball (avtomatik, tahlilsiz)
  2. Shu shartlarga tushmasa -> OpenAI'ga to'liq 12 bandli rasmiy mezon
     (barcha 5 daraja tavsifi bilan) VA har bir band bo'yicha juda batafsil,
     qattiq tekshiruv qoidalari (grammatik istisnolar, hallucination taqig'i,
     "qora ro'yxat" va h.k.) yuboriladi. AI har bir banddan 0/0.5/1/1.5/2 ball
     qo'yadi HAMDA har bir banddagi ANIQ xatolarni (mavjud bo'lsa) sanab
     beradi. 24 ballik yig'indi olinib, rasmiy jadval orqali 75 ballikka
     o'tkaziladi (scoring.py).
  3. Natija (har band bo'yicha ball + aniq xatolar + ogohlantirishlar +
     umumiy izoh) `format_evaluation_messages()` orqali talabgorga
     yuboriladigan tayyor HTML xabar(lar)ga aylantiriladi.

Ishlatish uchun: Railway'da (yoki .env'da) OPENAI_API_KEY'ni qo'ying.
Boshqa hech narsa sozlash shart emas — bu fayl to'g'ridan-to'g'ri
https://api.openai.com/v1/chat/completions'ga so'rov yuboradi.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from dataclasses import dataclass, field

import httpx

from bot.config import settings
from bot.services.scoring import (
    AUTO_REJECT_SCORE_24,
    AUTO_ZERO_SCORE_24,
    MIN_ESSAY_WORDS,
    convert_essay_24_to_75,
)

OPENAI_CHAT_URL = "https://api.openai.com/v1/chat/completions"


class NotConfiguredError(RuntimeError):
    """OPENAI_API_KEY sozlanmagan bo'lsa ko'tariladi."""


class AutoRejectReason:
    NOT_WRITTEN = "yozilmagan"
    TOO_SHORT = "100 so'zdan kam"


@dataclass
class EssayGradeResult:
    criteria_scores: dict[str, float] | None  # None bo'lsa avto-rad qilingan (yozilmagan/qisqa)
    total_score_24: float
    converted_score_75: int
    auto_reject_reason: str | None
    feedback: str | None = None  # umumiy_izoh
    band_errors: dict[str, list[str]] | None = None  # {"1": ["xato — to'g'risi: ..."], ...}
    warnings: list[str] = field(default_factory=list)  # ball kesmaydigan ogohlantirishlar


def count_words(text: str) -> int:
    return len([w for w in text.split() if w.strip()])


# --------------------------------------------------------------------------- #
# Rasmiy 12 bandli mezon — har biri 5 daraja tavsifi bilan TO'LIQ.
# Manba: "Yozma ish (esse)ni baholash mezoni" rasmiy hujjati.
# Har bir band: 2 / 1.5 / 1 / 0.5 / 0 ball darajalari.
# --------------------------------------------------------------------------- #
CRITERIA_RUBRIC = """
JAMI 12 BAND, HAR BIRI 0 DAN 2 BALLGACHA (0 / 0.5 / 1 / 1.5 / 2), JAMI MAKSIMAL 24 BALL.

TOPSHIRIQ TALABLARINING BAJARILGANLIGI:

1-band — Uslub:
  2: Esse to'liq publitsistik uslubda yozilgan.
  1.5: Ayrim o'rinlarda publitsistik uslubdan chekinilgan.
  1: Esse qisman publitsistik uslubda yozilgan.
  0.5: Esse to'liq badiiy uslubda yozilgan.
  0: Esse to'liq so'zlashuv uslubida yozilgan.

2-band — Vaziyat yuzasidan qarashlar va shaxsiy fikr:
  2: Har ikkala qarash hamda talabgorning shaxsiy qarashlari to'la yoritilgan.
  1.5: Har ikkala qarash yoritilgan, talabgorning shaxsiy fikri yoritilmagan.
  1: Qarashlarning bittasi to'la yoritilgan.
  0.5: Qarashlarning faqat bittasi qisman yoritilgan.
  0: Qarashlar yoritilmagan.

3-band — Dalillash:
  2: Har ikkala qarash dalillar bilan asoslangan.
  1.5: Faqat bitta qarash dalillangan.
  1: Har ikkala qarash uchun keltirilgan ayrim dalillar vaziyatga mos emas.
  0.5: Har ikkala qarash uchun keltirilgan dalillar vaziyatga mos emas.
  0: Har ikkala qarash dalillanmagan.

MATN YAXLITLIGI (NUTQ KOMPOZITSIYASI, NUTQNING MANTIQIYLIGI):

4-band — Kirish/asosiy qism/xulosa:
  2: Kirish, asosiy qism va xulosa to'la yoritib berilgan.
  1.5: Esse qismlaridan faqat ikkitasi to'la yoritilgan.
  1: Esse qismlaridan ikkitasi yuza yoritilgan.
  0.5: Esse qismlaridan faqat bittasi to'la yoritilgan.
  0: Esse qismlaridan faqat bittasi yuza yoritilgan.

5-band — Mantiqiy qurilish va xatboshilar:
  2: Mantiqiy qurilishda xatolik kuzatilmagan, xatboshilarga to'g'ri ajratilgan.
  1.5: Mantiqiy qurilishda yoki xatboshilarga ajratishda 1-2 o'rinda xatolik.
  1: Mantiqiy qurilishda yoki xatboshilarga ajratishda 3-4 o'rinda xatolik.
  0.5: Mantiqiy qurilishda yoki xatboshilarga ajratishda 5-6 o'rinda xatolik.
  0: Mantiqiy qurilishda 7 va undan ko'p o'rinda xatolik, xatboshilarga umuman ajratilmagan.

6-band — Mantiqiy-mazmuniy izchillik:
  2: To'liq rioya qilingan, fikrlar takrori kuzatilmagan.
  1.5: Fikrlar takrori 1-2 o'rinda, izchillik buzilmagan.
  1: Fikrlar takrori 3-4 o'rinda, izchillik buzilgan.
  0.5: Fikrlar takrori 5-6 o'rinda, izchillik buzilgan.
  0: Fikrlar takrori 7 va undan ortiq o'rinda, izchillik buzilgan.

SAVODXONLIK (NUTQNING TO'G'RILIGI):

7-band — Imlo:
  2: Imlo xatoligi umuman yo'q.
  1.5: Imlo xatoligi 1-2 o'rinda.
  1: Imlo xatoligi 3-4 o'rinda.
  0.5: Imlo xatoligi 5-6 o'rinda.
  0: Imlo xatoligi 7 va undan ortiq o'rinda.

8-band — Punktuatsiya:
  2: Punktuatsion xatolik umuman yo'q.
  1.5: 1-2 o'rinda.
  1: 3-4 o'rinda.
  0.5: 5-6 o'rinda.
  0: 7 va undan ortiq o'rinda.

TIL BIRLIKLARI USLUBIYATI (NUTQNING JO'YALILIGI):

9-band — Qo'shimcha qo'llash:
  2: Xatolik umuman yo'q.
  1.5: 1-2 o'rinda xatolik.
  1: 3-4 o'rinda xatolik.
  0.5: 5-6 o'rinda xatolik.
  0: 7 va undan ortiq o'rinda xatolik.

10-band — So'z qo'llash bilan bog'liq uslubiy xatolar (so'zni noto'g'ri qo'llash,
noo'rin takrorlash, ortiqcha qo'llash, tushirib qoldirish, bog'lovchi/kiritma bilan
bog'liq xatolik):
  2: Kuzatilmagan.
  1.5: 1-2 o'rinda.
  1: 3-4 o'rinda.
  0.5: 5-6 o'rinda.
  0: 7 va undan ko'p o'rinda.

LUG'AT BOYLIGI (NUTQNING BOYLIGI, IFODALILIGI VA SOFLIGI):

11-band — Leksik xilma-xillik:
  2: Tasviriy ifodalar, maxsus leksik birliklar, barqaror birikmalardan unumli foydalanilgan.
  1.5: Shulardan ayrim o'rinlarda foydalanilgan.
  1: Foydalanilgan, lekin ayrim o'rinlarda noo'rin foydalanilgan.
  0.5: Leksik xilma-xillik kuzatilmagan, noo'rin foydalanilgan.
  0: Leksik xilma-xillik kuzatilmagan, umuman foydalanilmagan.

12-band — Sheva so'zlari, vulgarizm, varvarizm, parazit so'zlar:
  2: Umuman uchramaydi.
  1.5: 1-2 o'rinda uchragan, uslubiy g'alizlik yuzaga kelmagan.
  1: 3-4 o'rinda uchragan, uslubiy g'alizlik yuzaga kelgan.
  0.5: 5-6 o'rinda uchragan, uslubiy g'alizlik yuzaga kelgan.
  0: 7 va undan ko'p o'rinda uchragan, uslubiy g'alizlik yuzaga kelgan.

ESSE YOZILISHIGA QO'YILADIGAN TALABLAR (baholashda hisobga oling):
  - Fikr-mulohazalar publitsistik uslubda bayon qilinishi kerak.
  - Fikrlar mantiqiy izchillikda, adabiy til me'yorlariga amal qilgan holda ifodalanishi kerak.
  - Berilgan vaziyat matni aynan ko'chirilmasligi kerak.
  - Esse uch qismdan iborat bo'lishi kerak: kirish, asosiy qism, xulosa.
  - Esse uchun reja tuzilmaydi, epigraf qo'yilmaydi.
""".strip()

# Har bir band nomi — talabgorga yuboriladigan xabarda sarlavha sifatida ishlatiladi
BAND_TITLES: dict[str, str] = {
    "1": "Uslub",
    "2": "Vaziyat yuzasidan qarashlar va shaxsiy fikr",
    "3": "Dalillash",
    "4": "Kirish/asosiy qism/xulosa",
    "5": "Mantiqiy qurilish va xatboshilar",
    "6": "Mantiqiy-mazmuniy izchillik",
    "7": "Imlo",
    "8": "Punktuatsiya",
    "9": "Qo'shimcha qo'llash",
    "10": "So'z qo'llash bilan bog'liq uslubiy xatolar",
    "11": "Leksik xilma-xillik",
    "12": "Sheva so'zlari, vulgarizm, varvarizm, parazit so'zlar",
}

# --------------------------------------------------------------------------- #
# AI'ga yuboriladigan tizim ko'rsatmasi — juda batafsil, aniq va qattiq
# tekshiruv qoidalari bilan (grammatik istisnolar, hallucination taqig'i,
# hyperkorreksiya taqig'i va h.k.). "%%RUBRIC%%" o'rniga yuqoridagi
# CRITERIA_RUBRIC matni qo'yiladi.
# --------------------------------------------------------------------------- #
# Tizim ko'rsatmasi alohida faylda (essay_prompt.txt) — Esse-ai-tekshiruv botidagi
# eng so'nggi, sinalgan qoidalar bilan bir xil. Rasmiy mezon jadvali shu faylning
# ichida.
SYSTEM_INSTRUCTIONS = (Path(__file__).with_name("essay_prompt.txt")).read_text(encoding="utf-8")


def _build_prompt(text: str, topic: str, word_count: int) -> list[dict]:
    user = f"""ESSE MAVZUSI: {topic}

TALABGOR YOZGAN ESSE MATNI ({word_count} so'z):
\"\"\"
{text}
\"\"\"

Yuqoridagi barcha qoidalarga QAT'IY rioya qilib, esseni 12 band bo'yicha batafsil tahlil qil va FAQAT belgilangan JSON formatida javob ber."""
    return [
        {"role": "system", "content": SYSTEM_INSTRUCTIONS},
        {"role": "user", "content": user},
    ]


async def grade_essay(text: str | None, topic: str) -> EssayGradeResult:
    """Asosiy kirish nuqtasi: esseni tekshirib, EssayGradeResult qaytaradi."""
    if not text or not text.strip():
        return EssayGradeResult(
            criteria_scores=None,
            total_score_24=AUTO_ZERO_SCORE_24,
            converted_score_75=0,
            auto_reject_reason=AutoRejectReason.NOT_WRITTEN,
        )

    word_count = count_words(text)
    if word_count < MIN_ESSAY_WORDS:
        return EssayGradeResult(
            criteria_scores=None,
            total_score_24=AUTO_REJECT_SCORE_24,
            converted_score_75=convert_essay_24_to_75(AUTO_REJECT_SCORE_24),
            auto_reject_reason=AutoRejectReason.TOO_SHORT,
        )

    if settings.anthropic_api_key:
        return await grade_with_claude(text=text, topic=topic, word_count=word_count)
    return await grade_with_openai(text=text, topic=topic, word_count=word_count)


async def grade_with_openai(text: str, topic: str, word_count: int) -> EssayGradeResult:
    if not settings.openai_api_key:
        raise NotConfiguredError(
            "ANTHROPIC_API_KEY (Claude) sozlanmagan. Railway'da ANTHROPIC_API_KEY "
            "muhit o'zgaruvchisini qo'ying — boshqa hech narsa kerak emas."
        )

    # Railway'da OPENAI_MODEL o'zgaruvchisi bo'sh qatorga o'rnatilgan bo'lsa ham
    # (masalan avval yaratilgan-u to'ldirilmagan bo'lsa), OpenAI'ga bo'sh model
    # nomi yuborilib "400 Bad Request" bermasligi uchun standart (arzon)
    # qiymatga qaytamiz.
    model = settings.openai_model.strip() or "gpt-4o-mini"

    payload = {
        "model": model,
        "messages": _build_prompt(text, topic, word_count),
        "response_format": {"type": "json_object"},
        "temperature": 0.2,
        # Xarajatni nazorat qilish uchun javob uzunligiga chegara — 12 band +
        # xatolar + izohlar odatda bundan ancha kam sig'adi, lekin narxni
        # nazoratsiz oshirib yubormasligi uchun xavfsizlik chegarasi qo'yamiz.
        "max_tokens": 3000,
    }
    headers = {
        "Authorization": f"Bearer {settings.openai_api_key}",
        "Content-Type": "application/json",
    }

    async with httpx.AsyncClient(timeout=120) as client:
        resp = await client.post(OPENAI_CHAT_URL, json=payload, headers=headers)
        resp.raise_for_status()
        raw = resp.json()

    content = raw["choices"][0]["message"]["content"]
    data = json.loads(content)
    return _build_result(data)


def _build_result(data: dict) -> EssayGradeResult:
    allowed = [0, 0.5, 1, 1.5, 2]
    clean_scores: dict[str, float] = {}
    band_errors: dict[str, list[str]] = {}

    for band_data in data.get("bands", []):
        try:
            number = str(int(band_data.get("number")))
        except (TypeError, ValueError):
            continue
        if number not in [str(i) for i in range(1, 13)]:
            continue
        val = float(band_data.get("ball", 0) or 0)
        val = max(0.0, min(2.0, val))
        clean_scores[number] = min(allowed, key=lambda a: abs(a - val))
        errors = band_data.get("xatolar") or []
        band_errors[number] = [str(e).strip() for e in errors if str(e).strip()] or ["Xatolik aniqlanmadi"]

    # Modelning javobida biror band tushib qolgan bo'lsa ham tizim yiqilmasin —
    # yetishmagan bandlarga 0 ball va ogohlantiruvchi izoh bilan to'ldiramiz.
    for i in range(1, 13):
        key = str(i)
        if key not in clean_scores:
            clean_scores[key] = 0.0
            band_errors[key] = ["Model javobida bu band topilmadi (texnik xatolik)"]

    total_24 = round(sum(clean_scores.values()), 2)
    warnings = [str(w).strip() for w in (data.get("ogohlantirishlar") or []) if str(w).strip()]
    for key, prefix in (("kuchli", "Kuchli: "), ("kuchsiz", "Kuchsiz: ")):
        for item in (data.get(key) or [])[:4]:
            if str(item).strip():
                warnings.append(prefix + str(item).strip())

    return EssayGradeResult(
        criteria_scores=clean_scores,
        total_score_24=total_24,
        converted_score_75=convert_essay_24_to_75(total_24),
        auto_reject_reason=None,
        feedback=data.get("umumiy_izoh"),
        band_errors=band_errors,
        warnings=warnings,
    )



import logging
logger = logging.getLogger(__name__)

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"

_GRADE_TOOL = {
    "name": "baholash",
    "description": "Esseni 12 band bo'yicha baholash natijasini topshirish.",
    "input_schema": {
        "type": "object",
        "properties": {
            "bands": {
                "type": "array",
                "description": "Aynan 12 ta band (1 dan 12 gacha).",
                "items": {
                    "type": "object",
                    "properties": {
                        "number": {"type": "integer"},
                        "ball": {"type": "number", "enum": [0, 0.5, 1, 1.5, 2]},
                        "xatolar": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["number", "ball", "xatolar"],
                },
            },
            "umumiy_izoh": {"type": "string"},
            "ogohlantirishlar": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["bands"],
    },
}


def _extract_json(raw: str) -> dict:
    """Claude ba'zan JSONni ``` yoki qisqa matn bilan o'rab qaytaradi — faqat {...} ni olamiz."""
    t = raw.strip()
    first, last = t.find("{"), t.rfind("}")
    if first == -1 or last == -1 or last < first:
        raise ValueError("javobda JSON topilmadi")
    return json.loads(t[first : last + 1])


async def grade_with_claude(text: str, topic: str, word_count: int) -> EssayGradeResult:
    """Esseni Claude (Anthropic) orqali tekshiradi. Vaqtinchalik xatolarda (429/5xx/
    tarmoq/12 band to'liq emas) 4 martagacha qayta urinadi."""
    model = (settings.claude_model or "").strip() or "claude-sonnet-5-5"
    user = f"""MAVZU: {topic}

ESSE MATNI ({word_count} so'z):
{text}

Javobni faqat JSON ob'ekt sifatida qaytar (boshqa matnsiz).

QISQA FORMAT (shu yo'riqnoma yuqoridagi uzun javob formatidan USTUN): esseni mezon bo'yicha avvalgidek
sinchiklab tekshir va 12 bandning har biriga ball qo'y, lekin javobda FAQAT quyidagilar bo'lsin:
{{"bands": [{{"number": 1, "ball": 2, "xatolar": []}}, ... 12 ta band],
 "kuchli": ["2-3 ta juda qisqa gap, har biri 12 so'zdan oshmasin"],
 "kuchsiz": ["2-3 ta juda qisqa gap, ball kesilgan asosiy sabablar, har biri 12 so'zdan oshmasin"],
 "umumiy_izoh": "1-2 qisqa jumla"}}
"xatolar" massivlarini BO'SH qoldir, "ogohlantirishlar" yozma. Iqtibos va uzun tushuntirish keltirma."""
    payload = {
        "model": model,
        "max_tokens": 32000,
        # Katta tizim ko'rsatmasi har so'rovda bir xil — keshlab, narx va tezlikni kamaytiramiz
        "system": [{"type": "text", "text": SYSTEM_INSTRUCTIONS, "cache_control": {"type": "ephemeral"}}],
        "messages": [{"role": "user", "content": user}],
    }
    headers = {
        "x-api-key": settings.anthropic_api_key,
        "anthropic-version": "2023-06-01",
        "content-type": "application/json",
    }
    last_err: Exception | None = None
    for attempt in range(1, 5):
        try:
            async with httpx.AsyncClient(timeout=420) as client:
                resp = await client.post(ANTHROPIC_URL, json=payload, headers=headers)
            if resp.status_code == 429 or resp.status_code >= 500:
                raise httpx.HTTPStatusError(f"Claude {resp.status_code}", request=resp.request, response=resp)
            if resp.status_code == 400 and "tools" in payload:
                # Tool rejimi qabul qilinmadi — sababini loglab, oddiy matn rejimiga qaytamiz
                logger.warning("Claude 400 (tool rejimi): %s", resp.text[:600])
                payload.pop("tools", None)
                payload.pop("tool_choice", None)
                last_err = ValueError("Claude tool rejimini rad etdi")
                continue
            if resp.status_code >= 400:
                logger.warning("Claude %s: %s", resp.status_code, resp.text[:600])
            resp.raise_for_status()
            raw = resp.json()
            content = "".join(c.get("text", "") for c in raw.get("content", []) if c.get("type") == "text")
            tool_input = next(
                (c.get("input") for c in raw.get("content", []) if c.get("type") == "tool_use" and isinstance(c.get("input"), dict)),
                None,
            )
            try:
                data = tool_input if tool_input is not None else _extract_json(content)
            except (ValueError, json.JSONDecodeError):
                logger.warning(
                    "Claude javobi JSON emas (urinish %s, stop_reason=%s, uzunlik=%s): %r",
                    attempt, raw.get("stop_reason"), len(content), content[:400],
                )
                # Keyingi urinishda formatni qat'iyroq talab qilamiz
                payload["messages"] = [
                    {"role": "user", "content": user + "\n\nMUHIM: javob FAQAT bitta JSON ob'ekt bo'lsin, '{' belgisi bilan boshlansin va '}' bilan tugasin. Hech qanday izoh, kirish yoki rad etish matni yozma — esse qanday bo'lmasin (qisqa, mavzudan chetga chiqqan yoki g'alati bo'lsa ham) 12 bandni mezon bo'yicha baholab, JSON qaytar."}
                ]
                raise
            if not isinstance(data.get("bands"), list) or len(data["bands"]) != 12:
                raise ValueError("Claude javobida 12 ta band topilmadi")
            return _build_result(data)
        except (httpx.TransportError, ValueError, json.JSONDecodeError) as e:
            last_err = e
        except httpx.HTTPStatusError as e:
            if e.response.status_code != 429 and e.response.status_code < 500:
                raise
            last_err = e
        if attempt < 4:
            await asyncio.sleep(attempt * 4)
    raise last_err or RuntimeError("Claude javob bermadi")

# --------------------------------------------------------------------------- #
# Talabgorga yuboriladigan batafsil (12 bandlik) natija xabari
# --------------------------------------------------------------------------- #

# Telegram xabar chegarasi 4096 belgi — xavfsizlik uchun pastroq chegara olamiz,
# shunda bir nechta xabarga bo'linsa ham har biri kafolatlangan holda yetadi.
_MAX_TG_MESSAGE_LEN = 3500


def _escape_html(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# --------------------------------------------------------------------------- #
# 12 bandni rasmiy mezonning o'zidagi 5 ta tabiiy guruhga birlashtiramiz.
# Talabgorga aniq band raqami/ball emas — guruh darajasida Yaxshi/O'rtacha/Zaif
# ko'rsatiladi, chunki band-band aniq iqtibos (xato matnini keltirish) o'quvchi
# tomonidan e'tirozlarga sabab bo'lyapti. Bu yerda ESSE MATNIDAN HECH QANDAY
# IQTIBOS ishlatilmaydi — faqat qaysi guruhga ko'proq e'tibor kerakligi
# umumiy tarzda ko'rsatiladi.
# --------------------------------------------------------------------------- #
_GROUPS: list[tuple[str, str, list[str]]] = [
    ("1️⃣", "Topshiriq talablari (uslub, qarashlar, dalillash)", ["1", "2", "3"]),
    ("2️⃣", "Matn yaxlitligi (kirish, asosiy qism, xulosa, mantiqiy qurilish)", ["4", "5", "6"]),
    ("3️⃣", "Savodxonlik (imlo, punktuatsiya)", ["7", "8"]),
    ("4️⃣", "Til birliklari uslubiyati", ["9", "10"]),
    ("5️⃣", "Lug'at boyligi", ["11", "12"]),
]


def _group_label(avg: float) -> str:
    if avg >= 1.6:
        return "Yaxshi"
    if avg >= 0.9:
        return "O'rtacha"
    return "Zaif"


def _group_note(label: str, weak_titles: list[str]) -> str:
    if label == "Yaxshi":
        return "sezilarli kamchilik kuzatilmadi."
    weak_part = ", ".join(weak_titles) if weak_titles else "ayrim jihatlar"
    if label == "O'rtacha":
        return f"asosan yaxshi, lekin {weak_part} bo'yicha ayrim kamchiliklar bor — shu qismlarga ko'proq e'tibor bering."
    return f"{weak_part} bo'yicha jiddiy kamchiliklar bor — shu qismlarni qayta ko'rib chiqish tavsiya etiladi."


def format_evaluation_messages(result: EssayGradeResult) -> list[str]:
    """AI'ning 12 bandlik tahlilini talabgorga yuboriladigan tayyor HTML
    xabar(lar)ga aylantiradi.

    Band-band aniq ball va essedan olingan iqtibos (xato matni) ko'rsatilmaydi
    — bunday aniqlik talabgorlar tomonidan tez-tez e'tirozlarga sabab bo'lgan.
    Buning o'rniga 12 band rasmiy mezonning o'zidagi 5 ta tabiiy guruhga
    birlashtirilib, har biri uchun qisqa sifat bahosi (Yaxshi / O'rtacha /
    Zaif) va bir jumlalik umumiy izoh beriladi. Oxirida 24 va 75 ballik
    yakuniy natija hamda umumiy qisqa xulosa ko'rsatiladi.

    Agar `criteria_scores` bo'sh bo'lsa (esse yozilmagan yoki 100 so'zdan kam
    bo'lgani uchun avtomatik rad etilgan bo'lsa), bo'sh ro'yxat qaytaradi —
    bunday holda batafsil tahlil yo'q."""
    if not result.criteria_scores:
        return []

    strong = [w[len("Kuchli: "):] for w in (result.warnings or []) if w.startswith("Kuchli: ")]
    weak = [w[len("Kuchsiz: "):] for w in (result.warnings or []) if w.startswith("Kuchsiz: ")]
    if strong or weak:
        # Yangi qisqa format: ball + kuchli/kuchsiz tomonlar + qisqa izoh
        txt = f"📝 <b>Esse natijasi:</b> {result.total_score_24}/24 ({result.converted_score_75} ball)"
        if strong:
            txt += "\n\n✅ <b>Kuchli tomonlari:</b>\n" + "\n".join("• " + _escape_html(x) for x in strong)
        if weak:
            txt += "\n\n⚠️ <b>Kuchsiz tomonlari:</b>\n" + "\n".join("• " + _escape_html(x) for x in weak)
        if result.feedback:
            txt += f"\n\n💬 {_escape_html(result.feedback)}"
        return [txt]

    blocks: list[str] = []
    scores = result.criteria_scores
    errors_map = result.band_errors or {}

    group_lines = ["📋 <b>Esse tahlili:</b>"]
    for emoji, group_title, band_keys in _GROUPS:
        vals = [scores.get(k, 0.0) for k in band_keys]
        avg = sum(vals) / len(vals) if vals else 0.0
        label = _group_label(avg)

        weak_titles = []
        for k in band_keys:
            has_real_error = any(
                e.strip().lower() != "xatolik aniqlanmadi" for e in (errors_map.get(k) or [])
            )
            if has_real_error or scores.get(k, 2.0) < 1.0:
                weak_titles.append(BAND_TITLES.get(k, f"{k}-band"))

        note = _group_note(label, weak_titles)
        group_lines.append(
            f"{emoji} {_escape_html(group_title)}: <b>{label}</b> — {_escape_html(note)}"
        )

    blocks.append("\n".join(group_lines))

    summary = "📊 <b>Yakuniy natija:</b>\n"
    summary += f"24 ballik tizimda: <b>{result.total_score_24} / 24</b>\n"
    summary += f"75 ballik tizimda: <b>{result.converted_score_75} ball</b>"

    if result.feedback:
        summary += f"\n\n💬 {_escape_html(result.feedback)}"

    blocks.append(summary)

    # Bloklarni Telegram xabar uzunlik chegarasidan oshmaydigan qilib,
    # imkon qadar kamroq xabarga guruhlab yig'amiz.
    messages: list[str] = []
    current = ""
    for block in blocks:
        if current and len(current) + len(block) + 1 > _MAX_TG_MESSAGE_LEN:
            messages.append(current.strip())
            current = ""
        current += block + "\n"
    if current.strip():
        messages.append(current.strip())
    return messages
