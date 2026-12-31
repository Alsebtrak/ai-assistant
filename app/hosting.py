"""Еженедельный отчёт о хостинге и закрепление его в чате."""

import logging
import os
import shutil
from datetime import date

from aiogram import Bot
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import PinnedMessage

log = logging.getLogger(__name__)


def _meminfo() -> tuple[int, int]:
    info = {}
    with open("/proc/meminfo", encoding="utf-8") as handle:
        for line in handle:
            key, _, rest = line.partition(":")
            info[key] = int(rest.strip().split()[0])
    total = info.get("MemTotal", 0) // 1024
    available = info.get("MemAvailable", 0) // 1024
    return total, available


def _uptime() -> str:
    with open("/proc/uptime", encoding="utf-8") as handle:
        seconds = float(handle.read().split()[0])
    days = int(seconds // 86400)
    hours = int((seconds % 86400) // 3600)
    return f"{days} дн {hours} ч" if days else f"{hours} ч"


def format_report(
    day: date,
    disk_used_gb: float,
    disk_total_gb: float,
    disk_free_gb: float,
    mem_total: int,
    mem_free: int,
    load: str,
    uptime: str,
    balance: str | None = None,
) -> str:
    percent = round(disk_used_gb * 100 / disk_total_gb) if disk_total_gb else 0
    lines = [
        f"🖥 Хостинг, {day:%d.%m}",
        (f"Диск: {disk_used_gb:.1f} / {disk_total_gb:.1f} ГБ ({percent}%), "
         f"свободно {disk_free_gb:.1f} ГБ"),
        f"Память: свободно {mem_free} МБ из {mem_total} МБ",
        f"CPU: load {load}",
        f"Аптайм: {uptime}",
    ]
    if balance:
        lines.append(f"Баланс: {balance}")
    return "\n".join(lines)


def report(day: date, balance: str | None = None) -> str:
    usage = shutil.disk_usage("/")
    mem_total, mem_free = _meminfo()
    load = ", ".join(f"{value:.2f}" for value in os.getloadavg())
    return format_report(
        day,
        usage.used / 1024**3,
        usage.total / 1024**3,
        usage.free / 1024**3,
        mem_total,
        mem_free,
        load,
        _uptime(),
        balance,
    )


async def send_and_pin(bot: Bot, session: AsyncSession, user_id: int, text: str) -> int:
    """Отправляет отчёт и закрепляет его, снимая предыдущий пин."""
    previous = await session.get(PinnedMessage, user_id)
    if previous is not None:
        try:
            await bot.unpin_chat_message(user_id, message_id=previous.message_id)
        except Exception:  # noqa: BLE001 - старый пин мог быть удалён вручную
            log.warning("unpin previous failed for %s", previous.message_id)
    message = await bot.send_message(user_id, text)
    try:
        await bot.pin_chat_message(user_id, message.message_id, disable_notification=True)
    except Exception as exc:  # noqa: BLE001
        log.warning("pin failed: %s", str(exc)[:200])
    if previous is None:
        session.add(PinnedMessage(user_id=user_id, message_id=message.message_id))
    else:
        previous.message_id = message.message_id
    await session.commit()
    return message.message_id
