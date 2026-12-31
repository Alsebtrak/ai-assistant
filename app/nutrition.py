"""Контроль веса: оценка калорий по фото/тексту и итог дня."""

import base64
import logging
from datetime import date
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import health, llm
from app.config import settings
from app.extract import ExtractError, parse_json
from app.models import HealthProfile, MealLog, Measurement

MSK = ZoneInfo("Europe/Moscow")
log = logging.getLogger(__name__)
DIET_SHORT = {"green": "🟢 можно", "yellow": "🟡 осторожно", "red": "🔴 нельзя"}
ACTIVITY = {"sedentary": 1.2, "light": 1.375, "moderate": 1.55, "high": 1.725}
GOALS = {"lose": -500, "maintain": 0, "gain": 300}
GOAL_LABELS = {"lose": "похудение", "maintain": "удержание", "gain": "набор"}

MEAL_SYSTEM = (
    "Ты оцениваешь калорийность и БЖУ одного приёма пищи по фото или описанию. "
    "Учитывай размер порции: если он не указан и не виден, бери типичную порцию для взрослого. "
    "Оценка должна быть реалистичной для домашней и российской кухни, без завышения. "
    + health.DIET_RULES
    + " Дополнительно оцени блюдо по этим двум фильтрам и коротко объясни почему. "
    'Ответ — только JSON: {"description": "что это, до 100 символов", "kcal": 450, '
    '"protein": 25, "fat": 18, "carbs": 40, "confidence": "low|medium|high", '
    '"stol5": {"status": "green|yellow|red", "reason": "до 120 символов"}, '
    '"psoriasis": {"status": "green|yellow|red", "reason": "до 120 символов"}}. '
    "Значения — числа без единиц. green — можно, yellow — с оговоркой, red — нельзя. "
    "Если на фото не еда — верни kcal: 0, confidence: low и yellow в обоих фильтрах."
)


def bmi(weight_kg: float, height_cm: int) -> float:
    height = height_cm / 100
    return weight_kg / (height * height)


def bmi_label(value: float) -> str:
    if value < 18.5:
        return "недостаточный вес"
    if value < 25:
        return "норма"
    if value < 30:
        return "избыточный вес"
    if value < 35:
        return "ожирение I степени"
    if value < 40:
        return "ожирение II степени"
    return "ожирение III степени"


def bmr(sex: str, weight_kg: float, height_cm: int, age: int) -> float:
    base = 10 * weight_kg + 6.25 * height_cm - 5 * age
    return base + 5 if sex == "m" else base - 161


def tdee(sex: str, weight_kg: float, height_cm: int, age: int, activity: str) -> float:
    return bmr(sex, weight_kg, height_cm, age) * ACTIVITY.get(activity, 1.375)


def target_kcal(profile: HealthProfile) -> int:
    base = tdee(
        profile.sex, profile.weight_kg, profile.height_cm, profile.age, profile.activity
    )
    return round(base + GOALS.get(profile.goal, 0))


async def get_profile(session: AsyncSession, user_id: int) -> HealthProfile | None:
    return await session.get(HealthProfile, user_id)


async def last_weight(session: AsyncSession, user_id: int) -> tuple[float, date] | None:
    row = (
        await session.execute(
            select(Measurement.value, Measurement.measured_at)
            .where(Measurement.user_id == user_id, Measurement.name.ilike("%вес%"))
            .order_by(Measurement.measured_at.desc())
            .limit(1)
        )
    ).first()
    return (float(row[0]), row[1]) if row else None


def _number(data: dict, key: str, limit: float = 5000) -> float | None:
    try:
        value = float(data.get(key))
    except (TypeError, ValueError):
        return None
    if value < 0 or value > limit:
        return None
    return value


def _diet_block(block: Any, enforce: bool = False) -> dict[str, str]:
    block = block if isinstance(block, dict) else {}
    status = str(block.get("status") or "yellow").lower()
    if status not in health.STATUS_LABELS:
        status = "yellow"
    reason = str(block.get("reason") or "оценки нет").strip()
    if len(reason) > 140:
        reason = reason[:140].rstrip() + "…"
    if enforce:
        status = health.enforce_status(status, reason)
    return {"status": status, "reason": reason}


async def estimate_meal(
    text: str, image: tuple[bytes, str] | None = None
) -> dict[str, Any] | None:
    content: Any = text
    if image:
        data, mime = image
        encoded = base64.b64encode(data).decode()
        content = [
            {"type": "text", "text": text or "Оцени калорийность этого приёма пищи."},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}},
        ]
    messages = [{"role": "system", "content": MEAL_SYSTEM}, {"role": "user", "content": content}]
    data: dict | None = None
    for attempt in range(2):
        raw = await llm.chat(
            messages,
            model=settings.llm_vision_model if image else None,
            max_tokens=800,
        )
        try:
            data = parse_json(raw)
            break
        except ExtractError:
            log.warning("meal estimate: no JSON in answer, attempt %s, head=%r", attempt + 1, raw[:200])
            messages = messages + [
                {"role": "assistant", "content": raw[:1000]},
                {"role": "user", "content": "Ответь только JSON по схеме, без пояснений."},
            ]
    if data is None:
        log.warning("meal estimate failed: no JSON after retry")
        return None
    kcal = _number(data, "kcal")
    return {
        "description": str(data.get("description") or text or "приём пищи")[:200],
        "kcal": round(kcal or 0),
        "protein": _number(data, "protein", 500),
        "fat": _number(data, "fat", 500),
        "carbs": _number(data, "carbs", 1000),
        "confidence": str(data.get("confidence") or "low").lower(),
        "stol5": _diet_block(data.get("stol5"), enforce=True),
        "psoriasis": _diet_block(data.get("psoriasis")),
    }


async def save_meal(
    session: AsyncSession,
    user_id: int,
    day: date,
    estimate: dict[str, Any],
    source: str,
    confirmed: bool = True,
) -> MealLog:
    meal = MealLog(
        user_id=user_id,
        date=day,
        description=estimate["description"],
        kcal=estimate["kcal"],
        protein=estimate.get("protein"),
        fat=estimate.get("fat"),
        carbs=estimate.get("carbs"),
        source=source,
        confirmed=confirmed,
    )
    session.add(meal)
    await session.commit()
    return meal


async def clear_pending(session: AsyncSession, user_id: int, day: date) -> None:
    pending = (
        await session.scalars(
            select(MealLog).where(
                MealLog.user_id == user_id,
                MealLog.date == day,
                MealLog.confirmed.is_(False),
            )
        )
    ).all()
    for meal in pending:
        await session.delete(meal)
    if pending:
        await session.commit()


def format_meal(estimate: dict[str, Any]) -> str:
    macros = []
    for key, label in (("protein", "Б"), ("fat", "Ж"), ("carbs", "У")):
        value = estimate.get(key)
        if value is not None:
            macros.append(f"{label} {value:g}")
    certainty = {"low": "низкая", "medium": "средняя", "high": "высокая"}.get(
        estimate["confidence"], "низкая"
    )
    text = f"🍽 {estimate['description']}\n≈ {estimate['kcal']} ккал"
    if macros:
        text += " · " + " · ".join(macros)
    for key, title in (("stol5", "Стол №5"), ("psoriasis", "Псориаз")):
        block = estimate.get(key)
        if block:
            text += f"\n{DIET_SHORT[block['status']]} · {title}"
            if block["reason"]:
                text += f": {block['reason']}"
    text += f"\nТочность калорий: {certainty}. Поправить: /fix <ккал>"
    return text


async def day_totals(session: AsyncSession, user_id: int, day: date) -> tuple[int, float, float, float, int]:
    row = (
        await session.execute(
            select(
                func.coalesce(func.sum(MealLog.kcal), 0),
                func.coalesce(func.sum(MealLog.protein), 0),
                func.coalesce(func.sum(MealLog.fat), 0),
                func.coalesce(func.sum(MealLog.carbs), 0),
                func.count(MealLog.id),
            ).where(
                MealLog.user_id == user_id,
                MealLog.date == day,
                MealLog.confirmed.is_(True),
            )
        )
    ).one()
    return int(row[0]), float(row[1]), float(row[2]), float(row[3]), int(row[4])


MACRO_SPLIT = {"protein": (0.25, 4), "fat": (0.30, 9), "carbs": (0.45, 4)}


def macro_targets(target: int) -> dict[str, int]:
    return {
        key: round(target * share / kcal_per_gram)
        for key, (share, kcal_per_gram) in MACRO_SPLIT.items()
    }


def _rest(fact: float, norm: int) -> str:
    diff = round(norm - fact)
    return f"перебор {abs(diff)}" if diff < 0 else f"осталось {diff}"


def format_day(
    day: date,
    totals: tuple[int, float, float, float, int],
    target: int,
    weight: tuple[float, date] | None,
) -> str:
    kcal, protein, fat, carbs, meals = totals
    if not meals:
        return f"🍽 {day:%d.%m}: приёмов пищи не записано."
    lines = [
        f"🍽 Итог дня, {day:%d.%m}",
        f"Приёмов: {meals} · съедено {kcal} / {target} ккал",
    ]
    if kcal <= target:
        lines.append(f"Осталось: {target - kcal} ккал")
    else:
        lines.append(f"Перебор: {kcal - target} ккал")
    norms = macro_targets(target)
    for title, fact, key in (("Б", protein, "protein"), ("Ж", fat, "fat"), ("У", carbs, "carbs")):
        lines.append(f"{title}: {fact:.0f} / {norms[key]} г ({_rest(fact, norms[key])})")
    if weight:
        lines.append(f"Вес: {weight[0]:g} кг ({weight[1]:%d.%m})")
    return "\n".join(lines)


async def day_summary(session: AsyncSession, user_id: int, day: date) -> str:
    profile = await get_profile(session, user_id)
    totals = await day_totals(session, user_id, day)
    target = profile.target_kcal if profile else 2000
    weight = await last_weight(session, user_id)
    return format_day(day, totals, target, weight)


def bmi_card(profile: HealthProfile) -> str:
    value = bmi(profile.weight_kg, profile.height_cm)
    text = (
        f"⚖️ ИМТ {value:.1f} — {bmi_label(value)}\n"
        f"Рост {profile.height_cm} см, вес {profile.weight_kg:g} кг, "
        f"норма {profile.target_kcal} ккал ({GOAL_LABELS.get(profile.goal, profile.goal)})"
    )
    if profile.goal_weight_kg:
        delta = profile.weight_kg - profile.goal_weight_kg
        text += f"\nЦель: {profile.goal_weight_kg:g} кг"
        if delta > 0:
            text += f" (−{delta:g} кг)"
    return text
