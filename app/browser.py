"""Браузер для заданий по конкретному адресу: открыть страницу и ответить по её содержимому."""

import asyncio
import logging
import re

from app import llm
from app.config import settings
from app.prompts import ANSWER_STYLE
from app.router import is_safe_url
from app.text import URL_RE

log = logging.getLogger(__name__)
_lock = asyncio.Lock()
MAX_TEXT = 12000
TASK_WORDS = re.compile(
    r"\b(найди|открой|посмотри|проверь|узнай|сколько|какой|какая|какие|заполни|"
    r"покажи|есть ли|что там|сравни|выбери)\b",
    re.IGNORECASE,
)


def task_for(text: str) -> tuple[str, str] | None:
    """Адрес + конкретное задание: «открой <url> и найди …»."""
    match = URL_RE.search(text)
    if not match:
        return None
    url = match.group(0).rstrip(".,);")
    rest = re.sub(r"\s+", " ", text.replace(match.group(0), " ")).strip()
    if len(rest) >= 10 and TASK_WORDS.search(rest):
        return url, rest
    return None

SYSTEM = (
    ANSWER_STYLE
    + " Тебе дали текст открытой веб-страницы и задачу. Ответь по существу задачи, "
    "используя только содержимое страницы и ссылку. Если на странице этого нет — скажи "
    "прямо, что не нашёл, и перечисли, что на ней есть. Не выдумывай данные."
)


async def fetch_text(url: str) -> tuple[str, str] | None:
    if not is_safe_url(url):
        return None
    async with _lock:
        try:
            from playwright.async_api import async_playwright

            async with async_playwright() as playwright:
                browser = await playwright.chromium.launch(
                    headless=True,
                    args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
                )
                try:
                    page = await browser.new_page(
                        user_agent=(
                            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"
                        )
                    )

                    async def guard(route):
                        if is_safe_url(route.request.url):
                            await route.continue_()
                        else:
                            await route.abort()

                    await page.route("**/*", guard)
                    await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    await page.wait_for_timeout(2000)
                    title = await page.title()
                    text = await page.evaluate("document.body ? document.body.innerText : ''")
                finally:
                    await browser.close()
        except Exception as exc:  # noqa: BLE001
            log.warning("browser fetch failed for %s: %s", url, str(exc)[:200])
            return None
    return title, (text or "").strip()[:MAX_TEXT]


async def answer_task(url: str, task: str) -> str:
    page = await fetch_text(url)
    if page is None:
        return (
            "Не смог открыть страницу: сайт недоступен, требует входа или запрещён. "
            "Проверь адрес или пришли текст страницы."
        )
    title, text = page
    if not text:
        return f"Страница «{title}» открылась, но текста на ней нет — возможно, всё рисуется скриптами."
    return await llm.chat(
        [
            {"role": "system", "content": SYSTEM},
            {
                "role": "user",
                "content": f"Адрес: {url}\nЗаголовок: {title}\nЗадача: {task}\n\nТекст страницы:\n{text}",
            },
        ],
        model=settings.llm_answer_model,
        max_tokens=2000,
    )
