"""Диета «Стол №5» и дневник кожи: проверка еды, сбор метрик, недельный разбор."""

import base64
import csv
import io
from datetime import date, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import llm
from app.config import settings
from app.extract import ExtractError, parse_json
from app.models import FoodLog, SkinLog

MSK = ZoneInfo("Europe/Moscow")

TRIGGERS: dict[str, str] = {
    "alcohol": "Алкоголь",
    "nightshade": "Паслёновые",
    "sugar": "Сахар",
    "stress": "Стресс",
    "diet": "Жирное/жареное",
    "emollient": "Пропуск эмолентов",
    "sleep": "Недосып",
}
SCORES: dict[str, str] = {
    "itch": "Зуд",
    "flaking": "Шелушение",
    "redness": "Покраснение",
    "stress": "Стресс",
}
STATUS_LABELS = {"green": "🟢 Безопасно", "yellow": "🟡 С осторожностью", "red": "🔴 Запрещено"}
BLOCKS = {"stol5": "Стол №5", "psoriasis": "Псориаз"}

CRITICAL_WORDS = ("жарк", "фритюр", "копч", "консерв", "субпродукт", "печень")

DIET_RULES = (
    "Стол №5 (печень и желчный пузырь). Нельзя: тугоплавкие жиры (свиной, бараний), жарка "
    "и фритюр, мясные и грибные бульоны, субпродукты, консервы, копчёности, щавель, редис, "
    "сырой лук и чеснок, сдобное тесто. Можно: варка, запекание без корочки, пар, тушение "
    "с водой, нежирное мясо и птица, белая рыба, крупы, термически обработанные овощи. "
    "Псориаз. Триггеры: паслёновые (томаты, баклажаны, болгарский перец, много картофеля), "
    "цитрусовые (ограниченно), острый перец, уксус, гидрогенизированные жиры, фастфуд, "
    "алкоголь, избыток сахара, копчёности."
)

FOOD_SYSTEM = (
    "Ты проверяешь блюдо или состав продукта по двум независимым фильтрам. "
    + DIET_RULES
    + " Оценивай фильтры раздельно: одно и то же блюдо может быть зелёным для одного и жёлтым "
    'для другого. Ответ — только JSON: {"stol5": {"status": "green|yellow|red", "reason": "...", '
    '"advice": "..."}, "psoriasis": {"status": "green|yellow|red", "reason": "...", '
    '"advice": "..."}}. '
    "green — можно как есть; yellow — можно после замены ингредиента или способа "
    "приготовления либо в небольшом количестве; red — прямое противопоказание. "
    "reason — конкретные компоненты или способ приготовления, до 200 символов. "
    "advice — как исправить блюдо, до 300 символов. Если состав неизвестен, ставь yellow "
    "в обоих фильтрах и попроси уточнить ингредиенты в advice."
)


def enforce_status(status: str, reason: str) -> str:
    """Жарка и прочие прямые запреты Стола №5 не могут остаться «жёлтыми»."""
    if status == "yellow" and any(word in reason.lower() for word in CRITICAL_WORDS):
        return "red"
    return status


def _verdict(block: Any) -> dict[str, str]:
    block = block if isinstance(block, dict) else {}
    status = str(block.get("status") or "yellow").lower()
    if status not in STATUS_LABELS:
        status = "yellow"
    return {
        "status": status,
        "reason": str(block.get("reason") or "").strip()[:600],
        "advice": str(block.get("advice") or "").strip()[:600],
    }


def parse_verdicts(data: dict) -> dict[str, dict[str, str]]:
    stol_raw = data.get("stol5") or data.get("stol_5") or data.get("stol")
    if not isinstance(stol_raw, dict):  # старая схема: один общий вердикт
        single = _verdict(data)
        result = {"stol5": dict(single), "psoriasis": dict(single)}
    else:
        result = {"stol5": _verdict(stol_raw), "psoriasis": _verdict(data.get("psoriasis"))}
    result["stol5"]["status"] = enforce_status(
        result["stol5"]["status"], result["stol5"]["reason"]
    )
    return result


async def food_check(
    text: str, image: tuple[bytes, str] | None = None
) -> dict[str, dict[str, str]]:
    content: Any = text
    if image:
        data, mime = image
        encoded = base64.b64encode(data).decode()
        content = [
            {"type": "text", "text": text or "Проверь блюдо или состав на фото."},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
        ]
    raw = await llm.chat(
        [{"role": "system", "content": FOOD_SYSTEM}, {"role": "user", "content": content}],
        model=settings.llm_vision_model if image else None,
        max_tokens=800,
    )
    try:
        data = parse_json(raw)
    except ExtractError:
        fallback = {
            "status": "yellow",
            "reason": "модель не вернула разбор",
            "advice": "переформулируй состав словами и попробуй снова",
        }
        return {"stol5": dict(fallback), "psoriasis": dict(fallback)}
    return parse_verdicts(data)


def format_food(what: str, verdicts: dict[str, dict[str, str]]) -> str:
    blocks = []
    for key, title in BLOCKS.items():
        verdict = verdicts[key]
        lines = [f"{STATUS_LABELS[verdict['status']]} · {title}"]
        if verdict["reason"]:
            lines.append(f"Почему: {verdict['reason']}")
        if verdict["advice"]:
            label = "Совет" if verdict["status"] == "green" else "Как поправить"
            lines.append(f"{label}: {verdict['advice']}")
        blocks.append("\n".join(lines))
    return f"{what}\n\n" + "\n\n".join(blocks)


def combined(verdicts: dict[str, dict[str, str]]) -> dict[str, str]:
    """Худший статус и оба объяснения — для журнала."""
    order = {"green": 0, "yellow": 1, "red": 2}
    worst = max((verdict["status"] for verdict in verdicts.values()), key=order.get)
    reason = " | ".join(
        f"{BLOCKS[key]}: {verdicts[key]['reason']}" for key in BLOCKS if verdicts[key]["reason"]
    )
    advice = " | ".join(
        f"{BLOCKS[key]}: {verdicts[key]['advice']}" for key in BLOCKS if verdicts[key]["advice"]
    )
    return {"status": worst, "reason": reason, "advice": advice}


async def save_food(
    session: AsyncSession, user_id: int, what: str, verdicts: dict[str, dict[str, str]]
) -> None:
    verdict = combined(verdicts)
    session.add(
        FoodLog(
            user_id=user_id,
            raw_input=what[:2000],
            status=verdict["status"],
            reason=verdict["reason"] or None,
            advice=verdict["advice"] or None,
        )
    )
    await session.commit()


async def get_skin_log(session: AsyncSession, user_id: int, day: date) -> SkinLog:
    log = await session.scalar(
        select(SkinLog).where(SkinLog.user_id == user_id, SkinLog.date == day)
    )
    if log is None:
        log = SkinLog(user_id=user_id, date=day, triggers=[])
        session.add(log)
    return log


def skin_text(log: SkinLog) -> str:
    triggered = ", ".join(TRIGGERS.get(key, key) for key in (log.triggers or [])) or "нет"
    lines = ["🩺 Дневник кожи, " + f"{log.date:%d.%m}"]
    lines += [f"{title}: {getattr(log, field) or '—'} / 5" for field, title in SCORES.items()]
    lines += [f"Триггеры: {triggered}", "", "Отметь оценки 1–5 и триггеры, затем «Готово»."]
    if log.notes:
        lines.append(f"Заметка: {log.notes[:300]}")
    return "\n".join(lines)


def skin_keyboard(log: SkinLog) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for field, title in SCORES.items():
        row = [InlineKeyboardButton(text=title, callback_data="skin:noop")]
        current = getattr(log, field)
        for value in range(1, 6):
            mark = "•" if current == value else ""
            row.append(InlineKeyboardButton(text=f"{value}{mark}", callback_data=f"skin:{field}:{value}"))
        rows.append(row)
    active = set(log.triggers or [])
    toggles = [
        InlineKeyboardButton(
            text=("✅ " if key in active else "⬜ ") + title,
            callback_data=f"skin:tr:{key}",
        )
        for key, title in TRIGGERS.items()
    ]
    rows.extend([toggles[index : index + 2] for index in range(0, len(toggles), 2)])
    rows.append([InlineKeyboardButton(text="✅ Готово", callback_data="skin:done")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def _skin_day_score(log: SkinLog) -> float | None:
    values = [getattr(log, field) for field in ("itch", "flaking", "redness")]
    values = [value for value in values if value]
    return sum(values) / len(values) if values else None


def digest(rows: list[SkinLog], today: date) -> str:
    filled = [row for row in rows if _skin_day_score(row) is not None]
    if not filled:
        return "🩺 За неделю нет записей дневника кожи."
    since = today - timedelta(days=6)
    lines = [f"🩺 Неделя кожи ({since:%d.%m}–{today:%d.%m})"]
    lines.append(f"Средний балл: {sum(_skin_day_score(row) for row in filled) / len(filled):.1f}")
    for field, title in SCORES.items():
        values = [getattr(row, field) for row in filled if getattr(row, field)]
        if values:
            lines.append(f"{title}: {sum(values) / len(values):.1f}")
    counts: dict[str, int] = {}
    for row in filled:
        for key in row.triggers or []:
            counts[key] = counts.get(key, 0) + 1
    top = sorted(counts.items(), key=lambda item: item[1], reverse=True)[:3]
    if top:
        lines.append("Частые триггеры: " + ", ".join(f"{TRIGGERS.get(k, k)} ({n})" for k, n in top))

    scores = {row.date: _skin_day_score(row) for row in filled}
    for key, count in top:
        trigger_days = {row.date for row in filled if key in (row.triggers or [])}
        exposed = [
            score
            for day, score in scores.items()
            if (day - timedelta(days=1)) in trigger_days or (day - timedelta(days=2)) in trigger_days
        ]
        others = [score for day, score in scores.items() if day not in trigger_days]
        if len(exposed) >= 3 and len(others) >= 2:
            delta = sum(exposed) / len(exposed) - sum(others) / len(others)
            if delta >= 0.4:
                lines.append(
                    f"Связь (предварительно): после «{TRIGGERS.get(key, key)}» балл выше на {delta:.1f}"
                )
    lines.append(f"Записей: {len(filled)}/7")
    return "\n".join(lines)


def skin_csv(rows: list[SkinLog]) -> str:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        ["date", "itch", "flaking", "redness", "stress", "triggers", "notes", "photo_key"]
    )
    for row in rows:
        writer.writerow(
            [
                row.date.isoformat(),
                row.itch or "",
                row.flaking or "",
                row.redness or "",
                row.stress or "",
                ";".join(TRIGGERS.get(key, key) for key in (row.triggers or [])),
                row.notes or "",
                row.photo_key or "",
            ]
        )
    return buffer.getvalue()
