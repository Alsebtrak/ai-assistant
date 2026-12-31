"""Уход за растениями: что проверить сегодня и как понять ответ владельца.

План и все правила — в app/care_plan.yaml (копия D:\\flowers\\care-plan.md).
Здесь только расчёт по плану: напоминание — проверка, а не приказ полить.
"""

import re
import uuid
from datetime import date, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import storage
from app.models import Plant, PlantCheck, PlantState

PLAN: dict[str, Any] = yaml.safe_load(
    Path(__file__).with_name("care_plan.yaml").read_text(encoding="utf-8")
)
PLANTS: dict[str, dict] = {item["id"]: item for item in PLAN["plants"]}
PHOTOS = Path(__file__).with_name("plant_photos")
MSK = ZoneInfo(PLAN["meta"]["timezone"])

WINTER = {10, 11, 12, 1, 2}
SNOOZE_DAYS = int(PLAN["delivery"]["snooze_days"])
MAX_SENDS = int(PLAN["delivery"]["max_repeats"]) + 1
PHOTO_CHECK_DAYS = int(PLAN["delivery"].get("photo_check_days", 14))
PHOTO_CHECK_BATCH = int(PLAN["delivery"].get("photo_check_batch", 3))
REPOT_FEED_PAUSE = 42  # дней без подкормки после пересадки
CODE_RE = re.compile(r"\bP\d{2,3}b?\b", re.IGNORECASE)
ISO_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
TREND_LABELS = {
    "better": "📈 Стало лучше",
    "same": "➖ Без изменений",
    "worse": "📉 Стало хуже",
    "first": "🆕 Первое наблюдение",
}


def profile_of(plant: dict) -> dict:
    if plant.get("rules"):
        return plant["rules"]
    return PLAN["profiles"].get(plant.get("profile") or "", PLAN["profiles"]["unknown"])


def rules_of(plant: dict) -> dict:
    """Растение в общем горшке живёт по более строгому профилю (случай P14 и P15b)."""
    partner = plant.get("shared_pot")
    return profile_of(PLANTS[partner]) if partner else profile_of(plant)


def season(month: int) -> str:
    return "winter" if month in WINTER else "summer"


def _dry(value: float) -> str:
    if value < 1:
        return f"{value:g} см".replace(".", ",")
    low = int(value)
    high = low if value == low else low + 1
    return f"{low} см" if low == high else f"{low}–{high} см"


def is_due(plant: dict, state: PlantState, today: date) -> bool:
    if state.snooze_until and state.snooze_until >= today:
        return False
    if state.reminded_at == today or (state.repeats or 0) >= MAX_SENDS:
        return False
    rules = rules_of(plant)
    if rules.get("trigger_only"):
        return today.month in (rules.get("months_allowed") or [])
    interval = rules["interval"][season(today.month)]
    if interval <= 0:
        return False
    if state.last_watered is None:
        return True
    return (today - state.last_watered).days >= interval


def feed_due(plant: dict, state: PlantState, today: date) -> bool:
    feed = profile_of(plant).get("feed") or {}
    if not feed.get("dose") or today.month not in (feed.get("months") or []):
        return False
    if state.status == "sick":
        return False
    if state.repotted_at and (today - state.repotted_at).days < REPOT_FEED_PAUSE:
        return False
    if state.last_fed is None:
        return True
    return (today - state.last_fed).days >= (feed.get("every_days") or 30)


def photo_path(plant: dict) -> Path | None:
    ids = [plant["id"]]
    if plant.get("shared_pot"):
        ids.append(plant["shared_pot"])
    if plant["id"] == "P15b":  # литопс снят на фото кактуса
        ids.append("P14")
    for plant_id in ids:
        path = PHOTOS / f"{plant_id}.jpg"
        if path.exists():
            return path
    return None


def action_keyboard(plant_id: str, feed: bool) -> InlineKeyboardMarkup:
    row = [
        InlineKeyboardButton(text="✅ Полил", callback_data=f"plant:water:{plant_id}"),
        InlineKeyboardButton(text="💧 Влажно", callback_data=f"plant:wet:{plant_id}"),
    ]
    second = [InlineKeyboardButton(text="⏸ 2 дня", callback_data=f"plant:snooze:{plant_id}")]
    if feed:
        second.append(
            InlineKeyboardButton(text="🧪 Покормил", callback_data=f"plant:feed:{plant_id}")
        )
    return InlineKeyboardMarkup(inline_keyboard=[row, second])


def _card_text(plant: dict, water: bool, feed: bool) -> str:
    if plant.get("confidence") == "low":
        title = f"{plant['id']} · название не подтверждено"
    else:
        title = f"{plant['id']} · {plant['name']}"
    rules = rules_of(plant)
    lines = [title]
    if water:
        partner = plant.get("shared_pot")
        if partner:
            lines.append(f"Грунт сухой и Lithops ({partner}) сморщился? Тогда полить оба.")
        elif rules.get("trigger_only"):
            lines.append("Поливать только если сморщился.")
        else:
            depth = rules["dry_depth_cm"]
            if depth >= 99:
                lines.append("Просушить полностью.")
            else:
                lines.append(f"Проверь: сухо на {_dry(depth)}?")
            if rules.get("water"):
                lines.append(f"Полив: {rules['water']}")
            if rules.get("never"):
                lines.append(f"Нельзя: {rules['never']}")
    if feed:
        lines.append("Пора подкормить: половина дозы по влажной земле, не на листья.")
    if plant.get("care"):
        lines.append(f"💡 {plant['care']}")
    return "\n".join(lines)


def format_assessment(analysis: dict) -> str:
    lines = [TREND_LABELS.get(analysis.get("trend") or "first", TREND_LABELS["same"])]
    if analysis.get("assessment"):
        lines.append(f"Состояние: {analysis['assessment']}")
    issues = analysis.get("issues") or []
    if issues:
        lines.append("Замечания: " + "; ".join(str(item) for item in issues))
    if analysis.get("recommendations"):
        lines.append(f"💡 {analysis['recommendations']}")
    return "\n".join(lines)


def format_check(plant: dict, analysis: dict) -> str:
    return f"🌿 {plant['id']} · {plant['name']}\n" + format_assessment(analysis)


def format_candidate(data: dict) -> str:
    lines = [f"🆕 Похоже, это новое растение: {data.get('name') or '—'}"]
    if data.get("care"):
        lines.append(data["care"])
    lines.append(format_assessment(data))
    lines.append("Добавить в уход?")
    return "\n".join(lines)


def care_card(plant: dict) -> str:
    rules = rules_of(plant)
    lines = [f"🪴 {plant['id']} · {plant['name']}"]
    if plant.get("care"):
        lines.append(plant["care"])
    interval = rules.get("interval") or {}
    if rules.get("trigger_only"):
        lines.append(f"Полив: {rules.get('water') or 'только по триггеру'}")
    elif interval:
        lines.append(
            f"Полив: раз в ~{interval.get('summer', '?')} дн. летом и "
            f"~{interval.get('winter', '?')} дн. зимой; {rules.get('water') or ''}".strip()
        )
    depth = rules.get("dry_depth_cm")
    if depth is not None and not rules.get("trigger_only"):
        lines.append("Просушить полностью." if depth >= 99 else f"Проверять: сухо на {_dry(float(depth))}?")
    if rules.get("never"):
        lines.append(f"Нельзя: {rules['never']}")
    if rules.get("humidity"):
        lines.append(f"Влажность: {rules['humidity']}")
    feed = rules.get("feed") or {}
    if feed.get("dose"):
        months = ", ".join(str(month) for month in feed.get("months") or []) or "—"
        lines.append(
            f"Подкормка: доза {feed['dose']} от упаковки, раз в {feed.get('every_days', 30)} дн., "
            f"месяцы: {months}."
        )
    else:
        lines.append("Подкормка: не нужна.")
    lines.append(f"Отмечать в чате: «полил {plant['id']}».")
    return "\n".join(lines)


def _calendar(today: date) -> list[str]:
    tasks = []
    key = (today.month, today.day)
    if key == (10, 1):
        tasks.append(
            "🍂 Зимний режим: интервалы длиннее, подкормки до марта стоп, "
            "убрать от холодного стекла."
        )
    if key == (3, 1):
        tasks.append("🌱 Проверить корни и необходимость пересадки, вернуть летний режим.")
    if key == (5, 1):
        tasks.append("🌵 Однократная подкормка кактуса удобрением для кактусов.")
    if today.day == 1:  # shortcut: «каждые 30 дней» раз в месяц, 1-го числа
        tasks.append("✂️ Прищипнуть Coleus (P13), повернуть горшки на 90°.")
    return tasks


def build_day(
    states: dict[str, PlantState], today: date, plants_list: list[dict] | None = None
) -> tuple[list[dict], str]:
    """Карточки по растениям на сегодня и общий текст (неделя, календарь)."""
    plants_list = PLAN["plants"] if plants_list is None else plants_list
    due = {
        plant["id"]: (
            is_due(plant, states[plant["id"]], today),
            feed_due(plant, states[plant["id"]], today),
        )
        for plant in plants_list
        if plant["id"] in states
    }
    # P14 и P15b в одном горшке: одна карточка вместо двух
    merged = {
        plant["shared_pot"]
        for plant in plants_list
        if plant.get("shared_pot")
        and plant["id"] in due
        and plant.get("shared_pot") in due
        and due[plant["id"]][0]
        and due[plant["shared_pot"]][0]
    }
    silent = sorted(pid for pid, state in states.items() if (state.repeats or 0) >= MAX_SENDS)

    cards = []
    for plant in plants_list:
        if plant["id"] not in due:
            continue
        water, feed = due[plant["id"]]
        if (not water and not feed) or plant["id"] in merged:
            continue
        cards.append(
            {
                "plant_id": plant["id"],
                "text": _card_text(plant, water, feed),
                "feed": feed,
            }
        )
        state = states[plant["id"]]
        state.reminded_at = today
        state.repeats = (state.repeats or 0) + 1

    lines: list[str] = []
    if today.weekday() == 0:
        lines.append("👁 Осмотреть нижнюю сторону листьев 5 растений по кругу, убрать жёлтые.")
        if silent:
            lines.append("Без ответа: " + ", ".join(silent) + " — проверь сегодня.")
    lines.extend(_calendar(today))
    if cards:
        lines.append("Можно и текстом: «полил P01 P22», «влажно P15».")
    return cards, "\n\n".join(lines).strip()


def _new_state(user_id: int, plant_id: str) -> PlantState:
    seed = (PLAN["state_schema"]["plants"] or {}).get(plant_id) or {}
    raw = seed.get("last_watered")
    return PlantState(
        user_id=user_id,
        plant_id=plant_id,
        last_watered=date.fromisoformat(raw) if raw else None,
    )


def plant_dict(row: Plant) -> dict:
    return {
        "id": row.code,
        "name": row.name,
        "profile": row.profile,
        "confidence": row.confidence,
        "care": row.care,
        "rules": row.rules or {},
        "photo_key": row.photo_key,
    }


async def custom_plants(session: AsyncSession, user_id: int) -> list[dict]:
    rows = (
        await session.scalars(
            select(Plant).where(Plant.user_id == user_id).order_by(Plant.code)
        )
    ).all()
    return [plant_dict(row) for row in rows]


async def all_plants(session: AsyncSession, user_id: int) -> list[dict]:
    return list(PLAN["plants"]) + await custom_plants(session, user_id)


async def find_plant(session: AsyncSession, user_id: int, code: str) -> dict | None:
    if code in PLANTS:
        return PLANTS[code]
    row = await session.get(Plant, (user_id, code))
    return plant_dict(row) if row else None


def next_code(codes: list[str]) -> str:
    numbers = [int(match.group()) for code in codes if (match := re.search(r"\d+", code))]
    return f"P{max(numbers, default=0) + 1:02d}"


async def photo_for(plant: dict) -> bytes | None:
    if plant.get("photo_key"):
        return await storage.get(plant["photo_key"])
    path = photo_path(plant)
    return path.read_bytes() if path else None


async def reference_photo(plant: dict, state: PlantState | None = None) -> bytes | None:
    if state and state.current_photo_key:
        return await storage.get(state.current_photo_key)
    return await photo_for(plant)


async def plant_states(
    session: AsyncSession, user_id: int, plants_list: list[dict]
) -> dict[str, PlantState]:
    rows = (
        await session.scalars(select(PlantState).where(PlantState.user_id == user_id))
    ).all()
    states = {row.plant_id: row for row in rows}
    for plant in plants_list:
        if plant["id"] not in states:
            states[plant["id"]] = _new_state(user_id, plant["id"])
            session.add(states[plant["id"]])
    return states


async def daily_cards(
    session: AsyncSession, user_id: int, today: date
) -> tuple[list[dict], str]:
    plants_list = await all_plants(session, user_id)
    states = await plant_states(session, user_id, plants_list)
    return build_day(states, today, plants_list)


def photo_request_batch(
    plants_list: list[dict], states: dict[str, PlantState], today: date
) -> list[dict]:
    """Растения, которым пора запросить фото: сначала ни разу не спрашивали."""
    due = [
        plant
        for plant in plants_list
        if plant["id"] in states
        and (
            states[plant["id"]].last_check_at is None
            or (today - states[plant["id"]].last_check_at).days >= PHOTO_CHECK_DAYS
        )
    ]
    fresh = [plant for plant in due if states[plant["id"]].photo_requested_at is None]
    if fresh:
        fresh.sort(key=lambda plant: (states[plant["id"]].last_check_at or date.min, plant["id"]))
        return fresh[:PHOTO_CHECK_BATCH]
    due.sort(
        key=lambda plant: (
            states[plant["id"]].photo_requested_at or date.min,
            states[plant["id"]].last_check_at or date.min,
            plant["id"],
        )
    )
    return due[:PHOTO_CHECK_BATCH]


async def last_check(session: AsyncSession, user_id: int, plant_id: str) -> PlantCheck | None:
    return await session.scalar(
        select(PlantCheck)
        .where(PlantCheck.user_id == user_id, PlantCheck.plant_id == plant_id)
        .order_by(PlantCheck.created_at.desc())
        .limit(1)
    )


async def record_check(
    session: AsyncSession,
    user_id: int,
    plant_id: str,
    photo_key: str,
    analysis: dict,
    today: date,
) -> PlantCheck:
    check = PlantCheck(
        id=uuid.uuid4(),
        user_id=user_id,
        plant_id=plant_id,
        photo_key=photo_key,
        trend=analysis.get("trend") or "first",
        assessment=analysis.get("assessment"),
        recommendations=analysis.get("recommendations"),
        issues=analysis.get("issues") or [],
    )
    session.add(check)
    state = await session.get(PlantState, (user_id, plant_id))
    if state is None:
        state = _new_state(user_id, plant_id)
        session.add(state)
    state.last_check_at = today
    return check


async def add_custom_plant(
    session: AsyncSession,
    user_id: int,
    data: dict,
    photo_key: str,
    today: date,
) -> tuple[dict, PlantState]:
    existing = [plant["id"] for plant in await all_plants(session, user_id)]
    code = next_code(existing)
    row = Plant(
        user_id=user_id,
        code=code,
        name=str(data.get("name") or "Новое растение")[:200],
        profile=str(data.get("profile") or "custom")[:50],
        confidence=str(data.get("confidence") or "medium")[:16],
        care=data.get("care"),
        rules=data.get("rules") or {},
        photo_key=photo_key,
    )
    session.add(row)
    state = await session.get(PlantState, (user_id, code))
    if state is None:
        state = _new_state(user_id, code)
        session.add(state)
    state.last_check_at = today
    session.add(
        PlantCheck(
            user_id=user_id,
            plant_id=code,
            photo_key=photo_key,
            trend="first",
            assessment=data.get("assessment"),
            recommendations=data.get("recommendations"),
            issues=data.get("issues") or [],
        )
    )
    return plant_dict(row), state


def parse_reply(text: str) -> dict | None:
    """«полил P01 P22», «влажно P15», «не трогай P07 до 2026-12-01», «болеет P04»."""
    text = (text or "").strip()
    codes = [code.upper() for code in CODE_RE.findall(text)]
    if not codes:
        return None
    low = text.lower()
    if re.match(r"^поли(л|ла)\b", low):
        action = "water"
    elif low.startswith("влажно"):
        action = "wet"
    elif low.startswith(("не трогай", "не поливай")):
        action = "snooze"
    elif low.startswith(("пересадил", "пересадила")):
        action = "repot"
    elif low.startswith("болеет"):
        action = "sick"
    elif low.startswith(("покормил", "покормила", "удобрил", "удобрила")):
        action = "feed"
    else:
        return None
    raw_date = ISO_DATE_RE.search(text)
    until = date.fromisoformat(raw_date.group()) if raw_date else None
    return {"action": action, "codes": codes, "until": until}


async def apply_reply(
    session: AsyncSession, user_id: int, parsed: dict, today: date
) -> str:
    lines = []
    for code in parsed["codes"]:
        if await find_plant(session, user_id, code) is None:
            lines.append(f"❓ {code} — такого растения нет в плане")
            continue
        state = await session.get(PlantState, (user_id, code))
        if state is None:
            state = _new_state(user_id, code)
            session.add(state)
        state.repeats = 0
        state.reminded_at = None

        action = parsed["action"]
        if action == "water":
            state.last_watered = today
            state.snooze_until = None
            state.status = "ok"
            lines.append(f"✅ {code} полит")
        elif action == "wet":
            state.snooze_until = today + timedelta(days=SNOOZE_DAYS)
            lines.append(f"💧 {code} влажно, отложил до {state.snooze_until:%d.%m}")
        elif action == "snooze":
            state.snooze_until = parsed.get("until") or today + timedelta(days=SNOOZE_DAYS)
            lines.append(f"⏸ {code} не трогать до {state.snooze_until:%d.%m}")
        elif action == "repot":
            state.repotted_at = today
            state.last_watered = today
            state.status = "ok"
            lines.append(f"🪴 {code} пересажен, подкормки 6 недель")
        elif action == "sick":
            state.status = "sick"
            lines.append(f"🩺 {code} болеет, не удобряю")
        else:
            state.last_fed = today
            lines.append(f"🧪 {code} подкормлен")
    return "\n".join(lines)
