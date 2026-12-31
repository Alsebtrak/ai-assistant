import logging
import uuid
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from aiogram import Bot, Dispatcher, F, Router
from aiogram.filters import BaseFilter, Command, CommandStart
from aiogram.types import (
    BufferedInputFile,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)
from arq import create_pool
from arq.connections import RedisSettings
from sqlalchemy import select

from app import (
    browser,
    general,
    health,
    hosting,
    nutrition,
    plant_vision,
    plants,
    storage,
    tags,
    voice,
    web,
)
from app.chart import render_chart
from app.config import settings
from app.db import SessionLocal, init_db
from app.memory import ask, index_document
from app.models import (
    Document,
    Entity,
    Fact,
    MealLog,
    Measurement,
    PendingPhoto,
    PendingPlant,
    PlantCheck,
    PlantState,
    SkinLog,
)
from app.router import (
    ask_metric,
    classify,
    ingest_link,
    list_memories,
    memory_text,
    metric_rows,
    record_metric,
    record_shot,
    remind,
    save_memory,
    search_answer,
    shot_stats,
)
from app.telegram import make_bot
from app.text import extract_url, split_message

log = logging.getLogger(__name__)
router = Router()

MAX_FILE = 20 * 1024 * 1024


class Allowed(BaseFilter):
    async def __call__(self, event: Message | CallbackQuery) -> bool:
        return bool(event.from_user and event.from_user.id in settings.allowed_ids)


router.message.filter(Allowed())
router.callback_query.filter(Allowed())


def keyboard(document_id: uuid.UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="✅ Сохранить", callback_data=f"save:{document_id}"),
                InlineKeyboardButton(text="🗑 Удалить", callback_data=f"drop:{document_id}"),
            ]
        ]
    )


def answer_keyboard(document_id: uuid.UUID) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="💾 Сохранить в память", callback_data=f"note:save:{document_id}"
                ),
                InlineKeyboardButton(
                    text="🗑 Удалить из памяти", callback_data=f"note:drop:{document_id}"
                ),
            ]
        ]
    )


async def send_answer(message: Message, answer: str, question: str) -> None:
    async with SessionLocal() as session:
        document = Document(
            user_id=message.from_user.id,
            kind="note",
            status="draft",
            raw_text=answer,
            summary=question[:500],
        )
        session.add(document)
        await session.flush()
        document_id = document.id
        await session.commit()

    parts = split_message(answer)
    for index, part in enumerate(parts):
        markup = answer_keyboard(document_id) if index == len(parts) - 1 else None
        await message.answer(part, reply_markup=markup)


@router.message(CommandStart())
async def start(message: Message) -> None:
    tags.set_tag("помощь")
    await message.answer(
        "Привет. Пришли фото документа или PDF — распознаю и предложу сохранить. "
        "Скажи «запомни …» (можно с фото) — сохраню фразу, «память» — покажу список. "
        "Еда: /food <блюдо или состав> или фото состава с подписью /food. "
        "Калории: /meal <что съел> или фото с подписью «еда», итог дня — /day. "
        "Целевой вес: /target 95. "
        "Хостинг: /hosting — диск, память, нагрузка; раз в неделю присылаю и закрепляю."
        "Любой свободный вопрос — /ask <вопрос> или просто напиши его: отвечу как нейросеть. "
        "Задание по адресу: /web <ссылка> <что сделать>."
        "Кожа: /skin — дневник на сегодня, «кожа: заметка» — текст, фото с подписью «кожа» — снимок. "
        "Цветы: фото с подписью «цветок» или «🪴 Растение» под фото — оценю состояние, "
        "а новое растение предложу добавить."
    )


@router.message(Command("food"))
async def on_food(message: Message) -> None:
    tags.set_tag("питание")
    text = (message.text or "").partition(" ")[2].strip()
    if not text:
        await message.answer("Напиши так: /food борщ со сметаной. Или пришли фото состава с подписью /food.")
        return
    await message.answer("Проверяю…")
    verdict = await health.food_check(text)
    async with SessionLocal() as session:
        await health.save_food(session, message.from_user.id, text, verdict)
    await message.answer(health.format_food(text, verdict))


class FoodPhoto(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        return (event.caption or "").lower().startswith("/food")


@router.message(F.photo, FoodPhoto())
async def on_food_photo(message: Message, bot: Bot) -> None:
    tags.set_tag("питание")
    caption = message.caption or ""
    text = caption[5:].strip()
    buffer = await bot.download(message.photo[-1])
    if buffer is None:
        await message.answer("Не смог скачать фото.")
        return
    await message.answer("Проверяю…")
    verdict = await health.food_check(text, (buffer.getvalue(), "image/jpeg"))
    what = text or "Состав на фото"
    async with SessionLocal() as session:
        await health.save_food(session, message.from_user.id, what, verdict)
    await message.answer(health.format_food(what, verdict))


@router.message(F.voice)
async def on_voice(message: Message, bot: Bot) -> None:
    tags.set_tag("ассистент")
    buffer = await bot.download(message.voice)
    if buffer is None:
        await message.answer("Не смог скачать голосовое.")
        return
    await message.answer("🎧 Слушаю…")
    text = await voice.transcribe(buffer.getvalue())
    if not text:
        await message.answer("Не разобрал голосовое. Попробуй ещё раз или напиши текстом.")
        return
    await message.answer(f"🎤 {text}")
    await process_text(message, text)


@router.message(Command("skin"))
async def on_skin(message: Message) -> None:
    tags.set_tag("кожа")
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        log = await health.get_skin_log(session, message.from_user.id, today)
        await session.commit()
        text = health.skin_text(log)
        markup = health.skin_keyboard(log)
    await message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("skin:"))
async def on_skin_action(callback: CallbackQuery) -> None:
    tags.set_tag("кожа")
    parts = (callback.data or "").split(":")
    action = parts[1]
    if action == "noop":
        await callback.answer("Нажми цифру 1–5")
        return
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        log = await health.get_skin_log(session, callback.from_user.id, today)
        if action == "done":
            log.completed = True
            await session.commit()
            await callback.message.edit_text(
                health.skin_text(log) + "\n\n✅ Записано", reply_markup=None
            )
            await callback.answer("Сохранено")
            return
        if action == "tr":
            key = parts[2]
            current = list(log.triggers or [])
            log.triggers = (
                [item for item in current if item != key] if key in current else current + [key]
            )
        elif action in health.SCORES:
            setattr(log, action, int(parts[2]))
        await session.commit()
        await callback.message.edit_text(
            health.skin_text(log), reply_markup=health.skin_keyboard(log)
        )
    await callback.answer()


def meal_keyboard(meal_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="✅ Добавить", callback_data=f"meal:add:{meal_id}"
                ),
                InlineKeyboardButton(
                    text="⏭ Пропустить", callback_data=f"meal:skip:{meal_id}"
                ),
            ]
        ]
    )


@router.message(Command("web"))
async def on_web(message: Message) -> None:
    tags.set_tag("веб")
    tail = (message.text or "").partition(" ")[2].strip()
    match = browser.URL_RE.search(tail)
    if not match:
        await message.answer(
            "Напиши адрес и задание: /web https://example.com найди цены на доставку."
        )
        return
    url = match.group(0).rstrip(".,);")
    task = tail.replace(match.group(0), " ").strip() or "кратко перескажи, что на странице"
    await message.answer("Открываю страницу…")
    answer = await browser.answer_task(url, task)
    for part in split_message(answer):
        await message.answer(part)


@router.message(Command("hosting"))
async def on_hosting(message: Message, bot: Bot) -> None:
    tags.set_tag("хостинг")
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        await hosting.send_and_pin(
            bot, session, message.from_user.id, hosting.report(today)
        )


@router.message(Command("ask"))
async def on_ask(message: Message) -> None:
    tags.set_tag("ассистент")
    text = (message.text or "").partition(" ")[2].strip()
    if not text:
        await message.answer("Напиши так: /ask что такое whois и как его проверить.")
        return
    await message.answer("Думаю…")
    answer = await general.ask_general(text)
    for part in split_message(answer):
        await message.answer(part)


@router.message(Command("meal"))
async def on_meal(message: Message) -> None:
    tags.set_tag("калории")
    text = (message.text or "").partition(" ")[2].strip()
    if not text:
        await message.answer(
            "Напиши так: /meal борщ 300 г и два куска хлеба. Или пришли фото еды с подписью «еда»."
        )
        return
    await message.answer("Считаю…")
    estimate = await nutrition.estimate_meal(text)
    if estimate is None:
        await message.answer("Не смог разобрать ответ модели. Попробуй ещё раз или уточни порцию текстом.")
        return
    today = datetime.now(nutrition.MSK).date()
    async with SessionLocal() as session:
        await nutrition.clear_pending(session, message.from_user.id, today)
        meal = await nutrition.save_meal(
            session, message.from_user.id, today, estimate, "text", confirmed=False
        )
    await message.answer(nutrition.format_meal(estimate), reply_markup=meal_keyboard(meal.id))


class MealPhoto(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        return (event.caption or "").lower().startswith(("еда", "калории"))


@router.message(F.photo, MealPhoto())
async def on_meal_photo(message: Message, bot: Bot) -> None:
    tags.set_tag("калории")
    await meal_from_image(message, bot, message.photo[-1], message.caption or "")


class MealImageFile(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        document = event.document
        return bool(
            document
            and (document.mime_type or "").startswith("image/")
            and (event.caption or "").lower().startswith(("еда", "калории"))
        )


@router.message(F.document, MealImageFile())
async def on_meal_image_file(message: Message, bot: Bot) -> None:
    tags.set_tag("калории")
    await meal_from_image(message, bot, message.document, message.caption or "")


async def meal_from_image(message: Message, bot: Bot, file, caption: str) -> None:
    tags.set_tag("калории")
    buffer = await bot.download(file)
    if buffer is None:
        await message.answer("Не смог скачать фото.")
        return
    await message.answer("Считаю…")
    estimate = await nutrition.estimate_meal(caption, (buffer.getvalue(), "image/jpeg"))
    if estimate is None:
        await message.answer(
            "Не смог разобрать фото. Пришли ещё раз или напиши текстом: /meal что съел."
        )
        return
    today = datetime.now(nutrition.MSK).date()
    async with SessionLocal() as session:
        await nutrition.clear_pending(session, message.from_user.id, today)
        meal = await nutrition.save_meal(
            session, message.from_user.id, today, estimate, "photo", confirmed=False
        )
    await message.answer(nutrition.format_meal(estimate), reply_markup=meal_keyboard(meal.id))


@router.callback_query(F.data.startswith("meal:"))
async def on_meal_action(callback: CallbackQuery) -> None:
    tags.set_tag("калории")
    _, action, raw_id = (callback.data or "").split(":")
    async with SessionLocal() as session:
        meal = await session.get(MealLog, uuid.UUID(raw_id))
        if meal is None or meal.user_id != callback.from_user.id:
            await callback.answer("Не нашёл")
            return
        day = meal.date
        if action == "add":
            meal.confirmed = True
            await session.commit()
            summary = await nutrition.day_summary(session, callback.from_user.id, day)
        else:
            await session.delete(meal)
            await session.commit()
            summary = ""
    await callback.message.edit_reply_markup(reply_markup=None)
    if summary:
        await callback.message.answer(summary)
    await callback.answer("Добавлено" if summary else "Пропущено")


@router.message(Command("fix"))
async def on_fix(message: Message) -> None:
    tags.set_tag("калории")
    value = (message.text or "").partition(" ")[2].strip()
    if not value.isdigit():
        await message.answer("Напиши так: /fix 450 — заменить калории последнего приёма пищи.")
        return
    today = datetime.now(nutrition.MSK).date()
    async with SessionLocal() as session:
        meal = await session.scalar(
            select(MealLog)
            .where(MealLog.user_id == message.from_user.id, MealLog.date == today)
            .order_by(MealLog.created_at.desc())
            .limit(1)
        )
        if meal is None:
            await message.answer("Сегодня ещё нет записей о еде.")
            return
        meal.kcal = int(value)
        await session.commit()
    await message.answer(f"Поправил: {meal.description[:80]} — {meal.kcal} ккал.")


@router.message(Command("day"))
async def on_day(message: Message) -> None:
    tags.set_tag("калории")
    today = datetime.now(nutrition.MSK).date()
    async with SessionLocal() as session:
        text = await nutrition.day_summary(session, message.from_user.id, today)
    await message.answer(text)


@router.message(Command("bmi"))
async def on_bmi(message: Message) -> None:
    tags.set_tag("калории")
    async with SessionLocal() as session:
        profile = await nutrition.get_profile(session, message.from_user.id)
    if profile is None:
        await message.answer("Профиль не настроен.")
        return
    await message.answer(nutrition.bmi_card(profile))


@router.message(Command("goal"))
async def on_goal(message: Message) -> None:
    tags.set_tag("калории")
    aliases = {
        "похудеть": "lose",
        "lose": "lose",
        "удержать": "maintain",
        "maintain": "maintain",
        "набрать": "gain",
        "gain": "gain",
    }
    argument = (message.text or "").partition(" ")[2].strip().lower()
    async with SessionLocal() as session:
        profile = await nutrition.get_profile(session, message.from_user.id)
        if profile is None:
            await message.answer("Профиль не настроен.")
            return
        goal = aliases.get(argument)
        if goal is None:
            await message.answer(
                nutrition.bmi_card(profile)
                + "\nСменить цель: /goal похудеть, /goal удержать или /goal набрать."
            )
            return
        profile.goal = goal
        profile.target_kcal = nutrition.target_kcal(profile)
        await session.commit()
    await message.answer(nutrition.bmi_card(profile))


@router.message(Command("target"))
async def on_target(message: Message) -> None:
    tags.set_tag("калории")
    value = (message.text or "").partition(" ")[2].strip().replace(",", ".")
    try:
        target_weight = float(value)
    except ValueError:
        await message.answer("Напиши так: /target 95 — целевой вес в кг.")
        return
    if target_weight < 40 or target_weight > 250:
        await message.answer("Целевой вес выглядит нереально. Напиши число от 40 до 250.")
        return
    async with SessionLocal() as session:
        profile = await nutrition.get_profile(session, message.from_user.id)
        if profile is None:
            await message.answer("Профиль не настроен.")
            return
        profile.goal_weight_kg = target_weight
        profile.goal = "lose" if target_weight < profile.weight_kg else "maintain"
        profile.target_kcal = nutrition.target_kcal(profile)
        await session.commit()
    await message.answer(nutrition.bmi_card(profile))


class SkinNote(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        return (event.text or "").strip().lower().startswith("кожа:")


class SkinPhoto(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        return (event.caption or "").lower().startswith("кожа")


@router.message(F.text, SkinNote())
async def on_skin_note(message: Message) -> None:
    tags.set_tag("кожа")
    text = (message.text or "").strip()
    note = text.split(":", 1)[1].strip()
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        log = await health.get_skin_log(session, message.from_user.id, today)
        log.notes = note[:2000] or None
        await session.commit()
    await message.answer("Записал заметку." if note else "Напиши так: «кожа: сухость на локтях».")


@router.message(F.photo, SkinPhoto())
async def on_skin_photo(message: Message, bot: Bot) -> None:
    tags.set_tag("кожа")
    buffer = await bot.download(message.photo[-1])
    if buffer is None:
        await message.answer("Не смог скачать фото.")
        return
    key = f"{message.from_user.id}/skin-{datetime.now(health.MSK):%Y%m%d}-{uuid.uuid4()}.jpg"
    await storage.put(key, buffer.getvalue(), "image/jpeg")
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        log = await health.get_skin_log(session, message.from_user.id, today)
        log.photo_key = key
        await session.commit()
    await message.answer("Фото привязал к сегодняшней записи.")


@router.message(Command("export"))
async def on_export(message: Message) -> None:
    tags.set_tag("кожа")
    async with SessionLocal() as session:
        rows = list(
            (
                await session.scalars(
                    select(SkinLog)
                    .where(SkinLog.user_id == message.from_user.id)
                    .order_by(SkinLog.date)
                )
            ).all()
        )
    data = health.skin_csv(rows).encode("utf-8-sig")
    await message.answer_document(
        BufferedInputFile(data, filename="skin_logs.csv"), caption=f"Дневник кожи: {len(rows)} записей"
    )


def memory_list_text(rows: list[Document]) -> str:
    if not rows:
        return "В памяти пока ничего нет. Напиши: «запомни …»."
    lines = ["🧠 Память:"]
    for index, row in enumerate(rows, start=1):
        preview = (row.raw_text or "фото").replace("\n", " ")[:60]
        lines.append(f"{index}. {row.created_at:%d.%m} — {preview}")
    return "\n".join(lines)


def memory_keyboard(rows: list[Document]) -> InlineKeyboardMarkup | None:
    if not rows:
        return None
    buttons = [
        InlineKeyboardButton(text=str(index), callback_data=f"mem:{row.id}")
        for index, row in enumerate(rows, start=1)
    ]
    keyboard = [buttons[:5]] + ([buttons[5:]] if len(buttons) > 5 else [])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


class MemoryPhoto(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        return memory_text(event.caption or "") is not None


@router.message(F.photo, MemoryPhoto())
async def on_memory_photo(message: Message, bot: Bot) -> None:
    tags.set_tag("память")
    phrase = memory_text(message.caption or "") or ""
    buffer = await bot.download(message.photo[-1])
    if buffer is None:
        await message.answer("Не смог скачать фото.")
        return
    document_id = uuid.uuid4()
    key = f"{message.from_user.id}/{document_id}.jpg"
    await storage.put(key, buffer.getvalue(), "image/jpeg")
    async with SessionLocal() as session:
        answer = await save_memory(session, message.from_user.id, phrase, key, "image/jpeg")
    await message.answer(answer)


@router.callback_query(F.data.startswith("mem:"))
async def on_memory_item(callback: CallbackQuery) -> None:
    tags.set_tag("память")
    memory_id = uuid.UUID((callback.data or "").split(":", 1)[1])
    async with SessionLocal() as session:
        document = await session.get(Document, memory_id)
        if document is None or document.user_id != callback.from_user.id:
            await callback.answer("Не нашёл")
            return
        text = document.raw_text or ""
        key = document.s3_key
    if key:
        data = await storage.get(key)
        await callback.message.answer_photo(
            BufferedInputFile(data, filename="memory.jpg"), caption=(text or "фото")[:1024]
        )
    elif text:
        await callback.message.answer(text)
    await callback.answer()


class PlantPhoto(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        caption = (event.caption or "").strip().lower()
        return caption.startswith(("цветок", "растение"))


@router.message(F.photo, PlantPhoto())
async def on_plant_photo(message: Message, bot: Bot) -> None:
    tags.set_tag("растения")
    buffer = await bot.download(message.photo[-1])
    if buffer is None:
        await message.answer("Не смог скачать фото.")
        return
    await process_plant_photo(message, message.from_user.id, buffer.getvalue())


def plant_choice_keyboard(
    pending_id,
    existing_code: str | None,
    candidates: list[str],
    names: dict[str, str],
    new_code: str,
) -> InlineKeyboardMarkup:
    rows = []
    codes = list(candidates)
    if existing_code and existing_code not in codes:
        codes.insert(0, existing_code)
    for code in codes[:4]:
        mark = "✅ " if code == existing_code else ""
        name = names.get(code) or code
        short = name if len(name) <= 40 else name[:39] + "…"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{mark}{short}",
                    callback_data=f"plantpick:{pending_id}:{code}",
                )
            ]
        )
    new_label = "🆕 Это новое — добавить" if codes else "✅ Добавить как новое"
    rows.append(
        [
            InlineKeyboardButton(text=new_label, callback_data=f"plantadd:yes:{pending_id}"),
            InlineKeyboardButton(text="❌ Не добавлять", callback_data=f"plantadd:no:{pending_id}"),
        ]
    )
    rows.append(
        [InlineKeyboardButton(text="🔍 Другое растение", callback_data=f"plantall:{pending_id}")]
    )
    return InlineKeyboardMarkup(inline_keyboard=rows)


def plant_check_keyboard(check_id) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="📌 Добавить как актуальное фото",
                    callback_data=f"plantcur:{check_id}",
                ),
                InlineKeyboardButton(
                    text="Пропустить", callback_data=f"plantskip:{check_id}"
                ),
            ]
        ]
    )


async def send_plant_check(
    message: Message,
    text: str,
    previous: bytes,
    reply_markup: InlineKeyboardMarkup | None = None,
) -> None:
    photo = BufferedInputFile(previous, filename="plant_previous.jpg")
    if len(text) <= 1024:
        await message.answer_photo(photo, caption=text, reply_markup=reply_markup)
        return
    await message.answer_photo(photo, caption="📷 Фото для сравнения (прошлое состояние)")
    parts = split_message(text)
    for index, part in enumerate(parts):
        markup = reply_markup if index == len(parts) - 1 else None
        await message.answer(part, reply_markup=markup)


async def process_plant_photo(message: Message, user_id: int, data: bytes) -> None:
    tags.set_tag("растения")
    await message.answer("Смотрю растение…")
    photo_key = f"{user_id}/plants/{uuid.uuid4()}.jpg"
    try:
        await storage.put(photo_key, data, "image/jpeg")
    except Exception:
        log.exception("plant photo save failed")
        await message.answer("Не смог сохранить фото растения. Попробуй ещё раз.")
        return
    async with SessionLocal() as session:
        known_plants = await plants.all_plants(session, user_id)
        states = await plants.plant_states(session, user_id, known_plants)
        refs = []
        for plant in known_plants:
            try:
                ref = await plants.reference_photo(plant, states.get(plant["id"]))
            except Exception:
                log.exception("plant reference photo failed")
                ref = None
            if ref:
                refs.append((plant["id"], ref))
    sheet = plant_vision.build_reference_sheet(refs)
    known = [(plant["id"], plant["name"]) for plant in known_plants]
    try:
        result = await plant_vision.analyze(known, (data, "image/jpeg"), sheet=sheet)
    except Exception:
        log.exception("plant analysis failed")
        await message.answer("Не смог разобрать фото растения. Попробуй ещё раз.")
        return

    existing_code = result.get("existing_code")
    candidate_codes = result.get("candidates") or []
    new_code = plants.next_code([plant["id"] for plant in known_plants])
    try:
        async with SessionLocal() as session:
            pending = PendingPlant(user_id=user_id, photo_key=photo_key, data=result)
            session.add(pending)
            await session.commit()
            pending_id = pending.id
    except Exception:
        log.exception("pending plant save failed")
        await message.answer("Не смог сохранить фото растения. Попробуй ещё раз.")
        return
    names = {plant["id"]: plant["name"] for plant in known_plants}
    if existing_code:
        lines = [
            f"🔎 Похоже, это {names.get(existing_code) or existing_code}.",
            "Подтверди или выбери другое растение — сравню с его прошлым фото.",
        ]
    else:
        lines = [plants.format_candidate(result)]
        if candidate_codes:
            lines.append("Если это не новое растение, выбери похожее ниже.")
    await message.answer(
        "\n".join(lines),
        reply_markup=plant_choice_keyboard(
            pending_id, existing_code, candidate_codes, names, new_code
        ),
    )


def photo_kind_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="🍽 Еда — калории", callback_data="photo:meal"),
                InlineKeyboardButton(text="📄 Документ", callback_data="photo:doc"),
                InlineKeyboardButton(text="🪴 Растение", callback_data="photo:plant"),
            ]
        ]
    )


@router.message(F.photo)
async def on_photo(message: Message, bot: Bot, arq) -> None:
    tags.set_tag("документы")
    if not (message.caption or "").strip():
        async with SessionLocal() as session:
            pending = await session.get(PendingPhoto, message.from_user.id)
            file_id = message.photo[-1].file_id
            if pending is None:
                session.add(PendingPhoto(user_id=message.from_user.id, file_id=file_id))
            else:
                pending.file_id = file_id
            await session.commit()
        await message.answer("Что это за фото?", reply_markup=photo_kind_keyboard())
        return
    await handle_file(message, bot, arq, message.photo[-1], "photo", "image/jpeg", "jpg")


@router.callback_query(F.data.startswith("photo:"))
async def on_photo_kind(callback: CallbackQuery, bot: Bot, arq) -> None:
    tags.set_tag("документы")
    kind = (callback.data or "").split(":")[1]
    async with SessionLocal() as session:
        pending = await session.get(PendingPhoto, callback.from_user.id)
        file_id = pending.file_id if pending else ""
        if pending is not None:
            await session.delete(pending)
            await session.commit()
    if not file_id:
        await callback.answer("Фото уже обработано, пришли заново")
        return
    buffer = await bot.download(file_id)
    if buffer is None:
        await callback.answer("Не смог скачать фото")
        return
    await callback.message.edit_reply_markup(reply_markup=None)
    if kind == "meal":
        await callback.answer("Считаю калории")
        estimate = await nutrition.estimate_meal("", (buffer.getvalue(), "image/jpeg"))
        if estimate is None:
            await callback.message.answer(
                "Не смог разобрать фото. Пришли ещё раз или напиши текстом: /meal что съел."
            )
            return
        today = datetime.now(nutrition.MSK).date()
        async with SessionLocal() as session:
            await nutrition.clear_pending(session, callback.from_user.id, today)
            meal = await nutrition.save_meal(
                session, callback.from_user.id, today, estimate, "photo", confirmed=False
            )
        await callback.message.answer(
            nutrition.format_meal(estimate), reply_markup=meal_keyboard(meal.id)
        )
        return
    if kind == "plant":
        await callback.answer()
        await process_plant_photo(callback.message, callback.from_user.id, buffer.getvalue())
        return
    document_id = uuid.uuid4()
    key = f"{callback.from_user.id}/{document_id}.jpg"
    await storage.put(key, buffer.getvalue(), "image/jpeg")
    async with SessionLocal() as session:
        session.add(
            Document(
                id=document_id,
                user_id=callback.from_user.id,
                kind="photo",
                mime="image/jpeg",
                s3_key=key,
            )
        )
        await session.commit()
    await arq.enqueue_job("process_document", str(document_id))
    await callback.answer("Разбираю документ")
    await callback.message.answer("Принял, разбираю…")


@router.message(F.document)
async def on_document(message: Message, bot: Bot, arq) -> None:
    tags.set_tag("документы")
    document = message.document
    name = (document.file_name or "").lower()
    if document.mime_type == "application/pdf":
        await handle_file(message, bot, arq, document, "pdf", "application/pdf", "pdf")
        return
    if name.endswith(".xlsx") or document.mime_type in {
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "application/vnd.ms-excel",
    }:
        await handle_file(
            message,
            bot,
            arq,
            document,
            "xlsx",
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            "xlsx",
        )
        return
    await message.answer("Пока понимаю фото, PDF и Excel (.xlsx).")


async def handle_file(
    message: Message, bot: Bot, arq, file, kind: str, mime: str, extension: str
) -> None:
    tags.set_tag("документы")
    if file.file_size and file.file_size > MAX_FILE:
        await message.answer("Файл больше 20 МБ — Telegram не отдаст его боту.")
        return

    document_id = uuid.uuid4()
    key = f"{message.from_user.id}/{document_id}.{extension}"

    buffer = await bot.download(file)
    if buffer is None:
        await message.answer("Не смог скачать файл.")
        return
    await storage.put(key, buffer.getvalue(), mime)

    async with SessionLocal() as session:
        session.add(
            Document(
                id=document_id,
                user_id=message.from_user.id,
                kind=kind,
                mime=mime,
                s3_key=key,
            )
        )
        await session.commit()

    await arq.enqueue_job("process_document", str(document_id))
    await message.answer("Принял, разбираю…")


class PlantReply(BaseFilter):
    async def __call__(self, event: Message) -> bool:
        return plants.parse_reply(event.text or "") is not None


@router.callback_query(F.data.startswith("plant:"))
async def on_plant_action(callback: CallbackQuery) -> None:
    tags.set_tag("растения")
    _, action, plant_id = (callback.data or "").split(":")
    parsed = {"action": action, "codes": [plant_id], "until": None}
    today = datetime.now(plants.MSK).date()
    async with SessionLocal() as session:
        answer = await plants.apply_reply(session, callback.from_user.id, parsed, today)
        await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer(answer)


@router.message(F.text, PlantReply())
async def on_plant_reply(message: Message) -> None:
    tags.set_tag("растения")
    parsed = plants.parse_reply(message.text or "")
    today = datetime.now(plants.MSK).date()
    async with SessionLocal() as session:
        answer = await plants.apply_reply(session, message.from_user.id, parsed, today)
        await session.commit()
    await message.answer(answer)


@router.callback_query(F.data.startswith("plantpick:"))
async def on_plant_pick(callback: CallbackQuery) -> None:
    tags.set_tag("растения")
    _, raw_id, code = (callback.data or "").split(":")
    code = code.upper()
    user_id = callback.from_user.id
    async with SessionLocal() as session:
        pending = await session.get(PendingPlant, uuid.UUID(raw_id))
        if pending is None or pending.user_id != user_id:
            await callback.answer("Уже обработано")
            return
        photo_key = pending.photo_key or ""
        data = pending.data or {}
        plant = await plants.find_plant(session, user_id, code)
        state = await session.get(PlantState, (user_id, code)) if plant else None
        await session.delete(pending)
        await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    if plant is None:
        await callback.answer("Не нашёл это растение")
        return
    await callback.answer("Сравниваю")
    try:
        current = await storage.get(photo_key)
    except Exception:
        log.exception("plant pending photo load failed")
        await callback.message.answer("Не смог загрузить фото. Пришли его ещё раз.")
        return
    previous = None
    try:
        previous = await plants.reference_photo(plant, state)
    except Exception:
        log.exception("plant previous photo failed")
    result = data
    if previous:
        try:
            comparison = await plant_vision.assess(
                plant["name"],
                (current, "image/jpeg"),
                (previous, "image/jpeg"),
                care=plant.get("care") or "",
            )
            result = {**comparison, "existing_code": code}
        except Exception:
            log.exception("plant comparison failed")
    today = datetime.now(plants.MSK).date()
    async with SessionLocal() as session:
        check = await plants.record_check(session, user_id, code, photo_key, result, today)
        check_id = check.id
        await session.commit()
    markup = plant_check_keyboard(check_id)
    text = plants.format_check(plant, result)
    if previous:
        await send_plant_check(callback.message, text, previous, reply_markup=markup)
    else:
        await callback.message.answer(text, reply_markup=markup)


@router.callback_query(F.data.startswith("plantcur:"))
async def on_plant_current(callback: CallbackQuery) -> None:
    tags.set_tag("растения")
    check_id = uuid.UUID((callback.data or "").split(":", 1)[1])
    async with SessionLocal() as session:
        check = await session.get(PlantCheck, check_id)
        if check is None or check.user_id != callback.from_user.id:
            await callback.answer("Не найдено")
            return
        state = await session.get(PlantState, (check.user_id, check.plant_id))
        if state is None:
            state = PlantState(user_id=check.user_id, plant_id=check.plant_id)
            session.add(state)
        state.current_photo_key = check.photo_key
        await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Фото стало актуальным")


@router.callback_query(F.data.startswith("plantskip:"))
async def on_plant_skip(callback: CallbackQuery) -> None:
    tags.set_tag("растения")
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Пропущено")


@router.callback_query(F.data.startswith("plantall:"))
async def on_plant_all(callback: CallbackQuery) -> None:
    tags.set_tag("растения")
    raw_id = (callback.data or "").split(":", 1)[1]
    user_id = callback.from_user.id
    async with SessionLocal() as session:
        pending = await session.get(PendingPlant, uuid.UUID(raw_id))
        if pending is None or pending.user_id != user_id:
            await callback.answer("Уже обработано")
            return
        known_plants = await plants.all_plants(session, user_id)
    rows = [
        [
            InlineKeyboardButton(
                text=(plant["name"] if len(plant["name"]) <= 40 else plant["name"][:39] + "…"),
                callback_data=f"plantpick:{raw_id}:{plant['id']}",
            )
        ]
        for plant in known_plants
    ]
    rows.append(
        [InlineKeyboardButton(text="❌ Отмена", callback_data=f"plantadd:no:{raw_id}")]
    )
    await callback.message.edit_reply_markup(
        reply_markup=InlineKeyboardMarkup(inline_keyboard=rows)
    )
    await callback.answer("Все растения")


@router.callback_query(F.data.startswith("plantadd:"))
async def on_plant_add(callback: CallbackQuery) -> None:
    tags.set_tag("растения")
    _, action, raw_id = (callback.data or "").split(":")
    today = datetime.now(plants.MSK).date()
    plant = None
    data: dict = {}
    async with SessionLocal() as session:
        pending = await session.get(PendingPlant, uuid.UUID(raw_id))
        if pending is None or pending.user_id != callback.from_user.id:
            await callback.answer("Уже обработано")
            return
        data = pending.data or {}
        if action == "yes":
            plant, _ = await plants.add_custom_plant(
                session, pending.user_id, data, pending.photo_key or "", today
            )
        await session.delete(pending)
        await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    if plant is None:
        await callback.answer("Не добавляю")
        return
    await callback.answer("Добавил")
    await callback.message.answer(
        plants.care_card(plant) + "\n\n" + plants.format_assessment(data)
    )


@router.message(F.text)
async def on_text(message: Message) -> None:
    await process_text(message, message.text or "")


async def process_text(message: Message, text: str) -> None:
    tags.set_tag("ассистент")
    log.info("ask user=%s len=%s", message.from_user.id, len(text))
    task = browser.task_for(text)
    if task:
        tags.set_tag("веб")
        await message.answer("Открываю страницу…")
        answer = await browser.answer_task(*task)
        for part in split_message(answer):
            await message.answer(part)
        return
    if memory_text(text) == "":
        tags.set_tag("память")
        async with SessionLocal() as session:
            rows = await list_memories(session, message.from_user.id)
        await message.answer(memory_list_text(rows), reply_markup=memory_keyboard(rows))
        return
    if text.strip().lower().startswith("калории:"):
        tags.set_tag("калории")
        what = text.split(":", 1)[1].strip()
        if what:
            await message.answer("Считаю…")
            estimate = await nutrition.estimate_meal(what)
            if estimate is None:
                await message.answer(
                    "Не смог разобрать ответ модели. Попробуй ещё раз или уточни порцию."
                )
                return
            today = datetime.now(nutrition.MSK).date()
            async with SessionLocal() as session:
                await nutrition.clear_pending(session, message.from_user.id, today)
                meal = await nutrition.save_meal(
                    session, message.from_user.id, today, estimate, "text", confirmed=False
                )
            await message.answer(
                nutrition.format_meal(estimate), reply_markup=meal_keyboard(meal.id)
            )
            return
    if text.strip().lower().startswith("еда:"):
        tags.set_tag("питание")
        what = text.split(":", 1)[1].strip()
        if what:
            await message.answer("Проверяю…")
            verdict = await health.food_check(what)
            async with SessionLocal() as session:
                await health.save_food(session, message.from_user.id, what, verdict)
            await message.answer(health.format_food(what, verdict))
            return
    await message.answer("Думаю…")

    try:
        async with SessionLocal() as session:
            intent = classify(text)
            log.info("intent=%s", intent)
            if intent == "link":
                tags.set_tag("документы")
                url = extract_url(text)
                answer = (
                    await ingest_link(session, message.from_user.id, url)
                    if url
                    else "Не нашёл ссылку."
                )
            elif intent == "remind":
                tags.set_tag("напоминания")
                answer = await remind(session, message.from_user.id, text)
            elif intent == "remember":
                tags.set_tag("память")
                answer = await save_memory(session, message.from_user.id, memory_text(text) or "")
            elif intent == "search":
                tags.set_tag("ассистент")
                await message.answer("Взял в работу 🔎")
                answer = await search_answer(text)
            elif intent == "chart":
                tags.set_tag("измерения")
                result = await metric_rows(session, message.from_user.id, text)
                if isinstance(result, list):
                    png = render_chart(result)
                    caption = f"{result[0].name}: {len(result)} точек"
                    if result[0].unit:
                        caption += f", {result[0].unit}"
                    await message.answer_photo(
                        BufferedInputFile(png, filename="chart.png"), caption=caption
                    )
                    return
                if result:
                    answer = result
                else:
                    answer = (await ask(session, message.from_user.id, text))[0]
            elif intent == "query":
                tags.set_tag("измерения")
                answer = await ask_metric(session, message.from_user.id, text)
                if answer is None:
                    answer = (await ask(session, message.from_user.id, text))[0]
            elif intent == "metric":
                tags.set_tag("измерения")
                answer = await record_metric(session, message.from_user.id, text)
            elif intent == "shot":
                tags.set_tag("стрельба")
                answer = await record_shot(session, message.from_user.id, text)
            elif intent == "shot_stats":
                tags.set_tag("стрельба")
                answer = await shot_stats(session, message.from_user.id)
            else:
                if web.is_personal(text):
                    answer, documents = await ask(session, message.from_user.id, text)
                    sources = [
                        f"• {(doc.summary or doc.raw_text or '')[:80]}…"
                        for doc in documents[:3]
                        if doc
                    ]
                    if sources:
                        answer += "\n\nИсточники:\n" + "\n".join(sources)
                else:
                    answer = await general.ask_general(text)
    except Exception:
        log.exception("ask failed")
        await message.answer("Не получилось ответить, попробуй ещё раз.")
        return

    answer = (answer or "").strip() or "Не смог сформулировать ответ, попробуй переформулировать вопрос."
    await send_answer(message, answer, text)


@router.callback_query(F.data.startswith("save:"))
async def on_save(callback: CallbackQuery) -> None:
    tags.set_tag("документы")
    document_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        document = await session.get(Document, document_id)
        if document is None or document.user_id != callback.from_user.id:
            await callback.answer("Документ не найден")
            return
        if document.status != "processed":
            await callback.answer("Уже обработано")
            return

        data = document.extracted or {}
        measured_at = document.doc_date or date.today()

        entity_ids: dict[str, uuid.UUID] = {}
        for item in data.get("entities") or []:
            entity = await session.scalar(
                select(Entity).where(
                    Entity.user_id == document.user_id,
                    Entity.kind == item["kind"],
                    Entity.name == item["name"],
                )
            )
            if entity is None:
                entity = Entity(
                    user_id=document.user_id,
                    kind=item["kind"],
                    name=item["name"],
                    attributes=item.get("attributes") or {},
                )
                session.add(entity)
                await session.flush()
            elif item.get("attributes"):
                entity.attributes = {**(entity.attributes or {}), **item["attributes"]}
            entity_ids[entity.name] = entity.id

        saved = 0
        for item in data.get("measurements") or []:
            if item.get("value") is None:
                continue
            try:
                value = Decimal(str(item["value"]))
                ref_low = Decimal(str(item["ref_low"])) if item.get("ref_low") is not None else None
                ref_high = (
                    Decimal(str(item["ref_high"])) if item.get("ref_high") is not None else None
                )
            except (InvalidOperation, ValueError):
                continue
            raw_date = item.get("measured_at")
            try:
                item_date = date.fromisoformat(raw_date) if raw_date else measured_at
            except ValueError:
                item_date = measured_at
            session.add(
                Measurement(
                    user_id=document.user_id,
                    entity_id=entity_ids.get(item.get("entity") or ""),
                    document_id=document.id,
                    name=item["name"],
                    category=item.get("category"),
                    value=value,
                    unit=item.get("unit"),
                    ref_low=ref_low,
                    ref_high=ref_high,
                    measured_at=item_date,
                )
            )
            saved += 1

        facts = 0
        for item in data.get("facts") or []:
            exists = await session.scalar(
                select(Fact.id).where(
                    Fact.user_id == document.user_id,
                    Fact.key == item["key"],
                    Fact.value == item["value"],
                    Fact.superseded_at.is_(None),
                )
            )
            if exists:
                continue
            session.add(
                Fact(
                    user_id=document.user_id,
                    entity_id=entity_ids.get(item.get("entity") or ""),
                    key=item["key"],
                    value=item["value"],
                    source_document_id=document.id,
                )
            )
            facts += 1

        document.status = "confirmed"
        await session.commit()

    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer(f"Сохранено: {saved} показателей, {facts} фактов")


@router.callback_query(F.data.startswith("drop:"))
async def on_drop(callback: CallbackQuery) -> None:
    tags.set_tag("документы")
    document_id = uuid.UUID(callback.data.split(":", 1)[1])
    async with SessionLocal() as session:
        document = await session.get(Document, document_id)
        if document and document.user_id == callback.from_user.id:
            document.status = "declined"
            await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Удалено")


@router.callback_query(F.data.startswith("note:save:"))
async def on_note_save(callback: CallbackQuery) -> None:
    tags.set_tag("память")
    document_id = uuid.UUID(callback.data.split(":")[2])
    async with SessionLocal() as session:
        document = await session.get(Document, document_id)
        if document is None or document.user_id != callback.from_user.id:
            await callback.answer("Не найдено")
            return
        if document.status == "processed":
            await callback.answer("Уже в памяти")
            return
        document.status = "processed"
        await index_document(session, document)
        await session.commit()

    await callback.message.edit_reply_markup(
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [
                    InlineKeyboardButton(
                        text="🗑 Удалить из памяти", callback_data=f"note:drop:{document_id}"
                    )
                ]
            ]
        )
    )
    await callback.answer("Сохранил в память")


@router.callback_query(F.data.startswith("note:drop:"))
async def on_note_drop(callback: CallbackQuery) -> None:
    tags.set_tag("память")
    document_id = uuid.UUID(callback.data.split(":")[2])
    async with SessionLocal() as session:
        document = await session.get(Document, document_id)
        if document and document.user_id == callback.from_user.id:
            await session.delete(document)
            await session.commit()
    await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Удалено из памяти")


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    await init_db()

    bot = make_bot()
    dispatcher = Dispatcher()
    dispatcher.include_router(router)

    arq = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    try:
        await dispatcher.start_polling(bot, arq=arq)
    finally:
        await arq.aclose()
        await bot.session.close()


if __name__ == "__main__":
    import asyncio

    asyncio.run(main())
