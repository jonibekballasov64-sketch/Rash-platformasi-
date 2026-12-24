"""Ustoz tashqarida tekshirgan esse ballarini bir marta bazaga yozadi
(pending_scores/*.json: {"entered_at": UTC vaqt, "scores_24": {urinish: ball}}).

Yozilgandan so'ng scored_at yangilanadi, shuning uchun qayta ishga tushganda
takrorlanmaydi. E'lon qilingan natijaga va keyinroq baholanganlarga tegilmaydi."""
from __future__ import annotations

import datetime as dt
import json
import logging
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from bot.db.base import get_session
from bot.db.models import Attempt, Test, TestType
from bot.services.scoring import convert_essay_24_to_75

logger = logging.getLogger(__name__)
SCORES_DIR = Path(__file__).resolve().parents[2] / "pending_scores"


async def import_pending_scores() -> None:
    for path in sorted(SCORES_DIR.glob("*.json")):
        try:
            spec = json.loads(path.read_text(encoding="utf-8"))
            await _apply(path.name, spec)
        except Exception:
            logger.exception("ESSE-BALL: %s qo'llanmadi", path.name)


async def _apply(name: str, spec: dict) -> None:
    cutoff = dt.datetime.fromisoformat(spec["entered_at"])
    scores = {int(k): float(v) for k, v in spec["scores_24"].items()}
    async with get_session() as session:
        rows = (
            await session.execute(
                select(Attempt)
                .join(Test, Test.id == Attempt.test_id)
                .where(Attempt.id.in_(list(scores)), Test.test_type == TestType.WITH_ESSAY)
                .options(selectinload(Attempt.essay))
            )
        ).scalars().all()
        done, published, already = [], [], []
        for a in rows:
            scored = a.essay.scored_at if a.essay else None
            if scored is not None and scored.replace(tzinfo=None) >= cutoff:
                already.append(a.id)
            elif a.published_at is not None:
                published.append(a.id)
            elif a.essay is not None:
                s24 = scores[a.id]
                s75 = float(convert_essay_24_to_75(s24))
                a.essay.total_score_24 = s24
                a.essay.converted_score_75 = s75
                a.essay.scored_at = dt.datetime.utcnow()
                a.essay_score_75 = s75
                done.append(a.id)
        await session.commit()
    logger.info(
        "ESSE-BALL: %s — kiritildi %s, avval bor %s, e'lon qilingan %s, topilmadi %s",
        name, len(done), len(already), published, sorted(set(scores) - {a.id for a in rows}),
    )
