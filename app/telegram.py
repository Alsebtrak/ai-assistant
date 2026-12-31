import asyncio
import logging

from aiogram import Bot
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import TelegramNetworkError
from aiogram.methods import TelegramMethod

from app import tags
from app.config import settings

log = logging.getLogger(__name__)
REQUEST_TIMEOUT = 15


class RetrySession(AiohttpSession):
    """Повторяет сетевые ошибки Telegram: связь до api.telegram.org нестабильна."""

    async def make_request(self, bot: Bot, method: TelegramMethod, timeout: int | None = None):
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                return await super().make_request(bot, method, timeout or REQUEST_TIMEOUT)
            except TelegramNetworkError as exc:
                last_error = exc
                log.warning("telegram retry %s: %s", attempt + 1, str(exc)[:120])
                await asyncio.sleep(1.5 * (attempt + 1))
        raise last_error  # type: ignore[misc]


class TaggedBot(Bot):
    """Добавляет хештег сервиса к тексту и подписи сообщения."""

    async def send_message(self, chat_id, text, **kwargs):
        return await super().send_message(chat_id, tags.tag_text(text), **kwargs)

    async def send_photo(self, chat_id, photo, **kwargs):
        caption = kwargs.get("caption")
        if caption:
            kwargs["caption"] = tags.tag_text(caption)
        return await super().send_photo(chat_id, photo, **kwargs)

    async def send_document(self, chat_id, document, **kwargs):
        caption = kwargs.get("caption")
        if caption:
            kwargs["caption"] = tags.tag_text(caption)
        return await super().send_document(chat_id, document, **kwargs)


def make_bot() -> Bot:
    """Telegram Bot API is blocked from Russian networks; set TELEGRAM_PROXY_URL if needed."""
    session = RetrySession(proxy=settings.telegram_proxy_url or None)
    return TaggedBot(token=settings.telegram_bot_token, session=session)
