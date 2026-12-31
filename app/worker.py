import io
import logging
import uuid
from datetime import UTC, datetime, timedelta
from typing import ClassVar
from zoneinfo import ZoneInfo

from aiogram.exceptions import TelegramForbiddenError
from aiogram.types import BufferedInputFile, InlineKeyboardButton, InlineKeyboardMarkup
from arq import cron
from arq.connections import RedisSettings
from pypdf import PdfReader
from sqlalchemy import delete, select

from app import health, hosting, nutrition, plants, storage, tags
from app.config import settings
from app.db import SessionLocal, init_db
from app.digest import build_digest
from app.extract import (
    ExtractError,
    extract_from_image,
    extract_from_table,
    extract_from_text,
)
from app.memory import index_document
from app.models import Document, MealLog, PendingPhoto, Reminder, SkinLog
from app.reminders import next_due
from app.sheets import xlsx_to_text
from app.telegram import make_bot
from app.text import split_message

log = logging.getLogger(__name__)


def pdf_text(data: bytes) -> str:
    reader = PdfReader(io.BytesIO(data))
    return "\n".join((page.extract_text() or "") for page in reader.pages).strip()


def describe(document: Document) -> str:
    data = document.extracted or {}
    lines = [f"📄 {data.get('title') or document.kind}", ""]
    if data.get("summary"):
        lines.append(data["summary"])
        lines.append("")

    entities = data.get("entities") or []
    if entities:
        lines.append("Объекты: " + ", ".join(f"{e['kind']} «{e['name']}»" for e in entities[:10]))
        lines.append("")

    measurements = data.get("measurements") or []
    if measurements:
        lines.append("Данные:")
        for item in measurements[:20]:
            value = item.get("value")
            unit = item.get("unit") or ""
            reference = ""
            if item.get("ref_low") is not None and item.get("ref_high") is not None:
                reference = f" (норма {item['ref_low']}–{item['ref_high']})"
            target = f" [{item['entity']}]" if item.get("entity") else ""
            lines.append(f"• {item['name']}{target}: {value} {unit}{reference}".rstrip())
        if len(measurements) > 20:
            lines.append(f"… и ещё {len(measurements) - 20}")

    facts = data.get("facts") or []
    if facts:
        lines.append("")
        lines.append("Факты: " + ", ".join(f"{f['key']}: {f['value']}" for f in facts[:10]))

    lines.append("")
    lines.append("Сохранить в память?")
    return "\n".join(lines)


async def notify(document: Document, text: str, with_buttons: bool) -> None:
    if not settings.telegram_bot_token:
        return
    bot = make_bot()
    try:
        markup = None
        if with_buttons:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="✅ Сохранить", callback_data=f"save:{document.id}"
                        ),
                        InlineKeyboardButton(
                            text="🗑 Удалить", callback_data=f"drop:{document.id}"
                        ),
                    ]
                ]
            )
        parts = split_message(text)
        for index, part in enumerate(parts):
            await bot.send_message(
                document.user_id,
                part,
                reply_markup=markup if index == len(parts) - 1 else None,
            )
    except Exception:
        log.exception("telegram notify failed")
    finally:
        await bot.session.close()


async def process_document(ctx, document_id: str) -> None:
    tags.set_tag("документы")
    async with SessionLocal() as session:
        document = await session.get(Document, uuid.UUID(document_id))
        if document is None or document.status != "pending":
            return

        try:
            if not document.s3_key:
                raise ExtractError("Файл не сохранён")
            data = await storage.get(document.s3_key)

            if document.kind == "pdf":
                text = pdf_text(data)
                if len(text) < 20:
                    raise ExtractError("В PDF нет текстового слоя — пришлите фото страницы")
                extracted = await extract_from_text(text)
            elif document.kind == "xlsx":
                text = xlsx_to_text(data)
                if len(text) < 20:
                    raise ExtractError("В таблице нет данных")
                extracted = await extract_from_table(text)
            else:
                extracted = await extract_from_image(data, document.mime or "image/jpeg")
        except ExtractError as exc:
            document.status = "failed"
            document.error = str(exc)
            await session.commit()
            await notify(document, f"⚠️ Не смог разобрать документ: {exc}", with_buttons=False)
            return
        except Exception as exc:
            log.exception("document processing failed")
            document.status = "failed"
            document.error = str(exc)[:500]
            await session.commit()
            await notify(document, "⚠️ Ошибка при обработке. Попробуй позже.", with_buttons=False)
            return

        document.extracted = extracted.model_dump(mode="json")
        document.raw_text = extracted.text
        document.summary = extracted.summary
        document.doc_date = extracted.doc_date
        document.status = "processed"
        document.processed_at = datetime.now(UTC)
        await index_document(session, document)
        await session.commit()

        await notify(document, describe(document), with_buttons=True)


MSK = ZoneInfo("Europe/Moscow")


async def send_digest(ctx) -> None:
    tags.set_tag("дайджест")
    if not settings.owner_telegram_id:
        return
    now = datetime.now(UTC)
    day_start = (
        datetime.now(MSK).replace(hour=0, minute=0, second=0, microsecond=0).astimezone(UTC)
    )
    day_end = day_start + timedelta(days=1)

    async with SessionLocal() as session:
        reminders = list(
            (
                await session.scalars(
                    select(Reminder)
                    .where(
                        Reminder.user_id == settings.owner_telegram_id,
                        Reminder.sent_at.is_(None),
                        Reminder.due_at >= day_start,
                        Reminder.due_at < day_end,
                    )
                    .order_by(Reminder.due_at)
                )
            ).all()
        )
        documents = list(
            (
                await session.scalars(
                    select(Document)
                    .where(
                        Document.user_id == settings.owner_telegram_id,
                        Document.created_at >= now - timedelta(days=1),
                        Document.status.in_(["processed", "confirmed"]),
                    )
                    .order_by(Document.created_at.desc())
                )
            ).all()
        )

    bot = make_bot()
    try:
        await bot.send_message(
            settings.owner_telegram_id, build_digest(reminders, documents, now)
        )
    finally:
        await bot.session.close()


async def deliver_reminders(bot, rows, now: datetime, commit) -> None:
    """Один сбой отправки не рвёт батч и не теряет успешные отметки."""
    for reminder in rows:
        try:
            await bot.send_message(reminder.user_id, f"⏰ {reminder.text}")
        except TelegramForbiddenError:
            log.warning("reminder dropped: user %s blocked bot", reminder.user_id)
            reminder.sent_at = now
            await commit()
            continue
        except Exception as exc:  # noqa: BLE001
            log.warning("reminder failed for %s: %s", reminder.user_id, str(exc)[:200])
            continue
        upcoming = next_due(reminder.due_at, reminder.repeat_days, now)
        if upcoming:
            reminder.due_at = upcoming
            reminder.sent_at = None
        else:
            reminder.sent_at = now
        await commit()


async def check_reminders(ctx) -> None:
    tags.set_tag("напоминания")
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        rows = list(
            (
                await session.scalars(
                    select(Reminder).where(
                        Reminder.sent_at.is_(None), Reminder.due_at <= now
                    )
                )
            ).all()
        )
        if not rows:
            return

        bot = make_bot()
        try:
            await deliver_reminders(bot, rows, now, session.commit)
        finally:
            await bot.session.close()


async def check_plants(ctx) -> None:
    tags.set_tag("растения")
    if not settings.owner_telegram_id:
        return
    today = datetime.now(plants.MSK).date()
    async with SessionLocal() as session:
        cards, summary = await plants.daily_cards(session, settings.owner_telegram_id, today)
        if not cards and not summary:
            return
        plant_map = {
            plant["id"]: plant
            for plant in await plants.all_plants(session, settings.owner_telegram_id)
        }
        bot = make_bot()
        try:
            for card in cards:
                markup = plants.action_keyboard(card["plant_id"], card["feed"])
                plant = plant_map.get(card["plant_id"])
                photo = None
                if plant:
                    try:
                        photo = await plants.photo_for(plant)
                    except Exception:
                        log.exception("plant photo load failed")
                if photo:
                    await bot.send_photo(
                        settings.owner_telegram_id,
                        BufferedInputFile(photo, filename=f"{card['plant_id']}.jpg"),
                        caption=card["text"],
                        reply_markup=markup,
                    )
                else:
                    await bot.send_message(
                        settings.owner_telegram_id, card["text"], reply_markup=markup
                    )
            for part in split_message(summary):
                await bot.send_message(settings.owner_telegram_id, part)
        except Exception:
            log.exception("plant reminder failed")
            await session.rollback()
            return
        finally:
            await bot.session.close()
        await session.commit()


async def request_plant_photos(ctx) -> None:
    tags.set_tag("растения")
    if not settings.owner_telegram_id:
        return
    today = datetime.now(plants.MSK).date()
    async with SessionLocal() as session:
        plant_list = await plants.all_plants(session, settings.owner_telegram_id)
        if not plant_list:
            return
        states = await plants.plant_states(session, settings.owner_telegram_id, plant_list)
        batch = plants.photo_request_batch(plant_list, states, today)
        if not batch:
            return
        lines = [
            f"📷 Пора проверить состояние растений ({today:%d.%m}).",
            "Пришли по одному фото — подпиши «цветок» или выбери «🪴 Растение» под фото:",
        ]
        lines.extend(f"• {plant['id']} — {plant['name']}" for plant in batch)
        bot = make_bot()
        try:
            await bot.send_message(settings.owner_telegram_id, "\n".join(lines))
        except Exception:
            log.exception("plant photo request failed")
            return
        finally:
            await bot.session.close()
        for plant in batch:
            states[plant["id"]].photo_requested_at = today
        await session.commit()


async def skin_reminder(ctx) -> None:
    tags.set_tag("кожа")
    if not settings.owner_telegram_id:
        return
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        log = await health.get_skin_log(session, settings.owner_telegram_id, today)
        await session.commit()
        text = health.skin_text(log)
        markup = health.skin_keyboard(log)
    bot = make_bot()
    try:
        await bot.send_message(settings.owner_telegram_id, text, reply_markup=markup)
    finally:
        await bot.session.close()


async def skin_digest(ctx) -> None:
    tags.set_tag("кожа")
    if not settings.owner_telegram_id:
        return
    today = datetime.now(health.MSK).date()
    async with SessionLocal() as session:
        rows = list(
            (
                await session.scalars(
                    select(SkinLog)
                    .where(
                        SkinLog.user_id == settings.owner_telegram_id,
                        SkinLog.date >= today - timedelta(days=6),
                        SkinLog.date <= today,
                    )
                    .order_by(SkinLog.date)
                )
            ).all()
        )
    bot = make_bot()
    try:
        await bot.send_message(settings.owner_telegram_id, health.digest(rows, today))
    finally:
        await bot.session.close()


async def meal_digest(ctx) -> None:
    tags.set_tag("калории")
    if not settings.owner_telegram_id:
        return
    today = datetime.now(nutrition.MSK).date()
    async with SessionLocal() as session:
        totals = await nutrition.day_totals(session, settings.owner_telegram_id, today)
        if not totals[4]:
            return
        text = await nutrition.day_summary(session, settings.owner_telegram_id, today)
    bot = make_bot()
    try:
        await bot.send_message(settings.owner_telegram_id, text)
    finally:
        await bot.session.close()


async def hosting_weekly(ctx) -> None:
    tags.set_tag("хостинг")
    if not settings.owner_telegram_id:
        return
    today = datetime.now(health.MSK).date()
    bot = make_bot()
    try:
        async with SessionLocal() as session:
            await hosting.send_and_pin(
                bot, session, settings.owner_telegram_id, hosting.report(today)
            )
    finally:
        await bot.session.close()


async def cleanup(ctx) -> None:
    now = datetime.now(UTC)
    async with SessionLocal() as session:
        await session.execute(
            delete(MealLog).where(
                MealLog.confirmed.is_(False), MealLog.created_at < now - timedelta(days=2)
            )
        )
        await session.execute(
            delete(PendingPhoto).where(PendingPhoto.created_at < now - timedelta(days=1))
        )
        await session.commit()


async def startup(ctx) -> None:
    await init_db()


class WorkerSettings:
    on_startup = startup
    functions: ClassVar = [
        process_document,
        check_reminders,
        send_digest,
        check_plants,
        request_plant_photos,
        skin_reminder,
        skin_digest,
        meal_digest,
        hosting_weekly,
        cleanup,
    ]
    cron_jobs: ClassVar = [
        cron(check_reminders, minute=set(range(60))),
        cron(send_digest, hour=6, minute=0),
        cron(check_plants, hour=7, minute=0),  # 10:00 МСК
        cron(request_plant_photos, weekday="sun", hour=7, minute=0),  # вс 10:00 МСК
        cron(skin_reminder, hour=18, minute=30),  # 21:30 МСК
        cron(skin_digest, weekday="mon", hour=7, minute=0),  # пн 10:00 МСК
        cron(meal_digest, hour=19, minute=0),  # 22:00 МСК
        cron(hosting_weekly, weekday="mon", hour=7, minute=0),  # пн 10:00 МСК
        cron(cleanup, hour=1, minute=0),  # 04:00 МСК
    ]
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
