"""Хештеги в исходящих сообщениях: один тег на сервис, для сортировки в Telegram."""

import re
from contextvars import ContextVar

Current = ContextVar("tag", default="бот")
TAG_LINE = re.compile(r"\n\n#\w+$")


def set_tag(name: str) -> None:
    Current.set(name)


def tag_text(text: str) -> str:
    tag = Current.get()
    if not text or f"#{tag}" in text or TAG_LINE.search(text):
        return text
    return f"{text}\n\n#{tag}"
