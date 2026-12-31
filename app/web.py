"""Поиск в интернете для общих вопросов: DuckDuckGo lite + ответ со ссылками."""

import re
from urllib.parse import parse_qs, urlparse

import httpx
from bs4 import BeautifulSoup

from app import llm
from app.config import settings
from app.prompts import ANSWER_STYLE

PERSONAL_RE = re.compile(
    r"\b(я|мне|меня|мой|моя|мои|моих|у меня|наш|наши|растен\w*|цвет\w*|полив\w*|"
    r"кож\w*|анализ\w*|вес|давлени\w*|квартир\w*|квитанц\w*|платеж\w*|памят\w*|"
    r"напомн\w*)\b",
    re.IGNORECASE,
)
QUESTION_RE = re.compile(
    r"\b(кто|что|где|когда|сколько|как|почему|зачем|какой|какая|какие|каких|чем|"
    r"стоит ли|можно ли)\b",
    re.IGNORECASE,
)


def looks_general(text: str) -> bool:
    """Вопрос не про личные данные — такой можно искать в интернете."""
    return len(text) >= 15 and bool(QUESTION_RE.search(text)) and not PERSONAL_RE.search(text)


def is_personal(text: str) -> bool:
    return bool(PERSONAL_RE.search(text))


def _url(href: str) -> str:
    if "uddg=" in href:
        query = parse_qs(urlparse(href).query)
        if query.get("uddg"):
            return query["uddg"][0]
    if href.startswith("//"):
        return f"https:{href}"
    return href if href.startswith("http") else ""


async def search(query: str, limit: int = 5) -> list[dict[str, str]]:
    try:
        async with httpx.AsyncClient(
            timeout=15, headers={"User-Agent": "Mozilla/5.0"}, follow_redirects=True
        ) as client:
            response = await client.get(
                "https://lite.duckduckgo.com/lite/", params={"q": query}
            )
        if response.status_code != 200:
            return []
        soup = BeautifulSoup(response.text, "html.parser")
        snippets = soup.select("td.result-snippet")
        results = []
        for index, link in enumerate(soup.select("a.result-link")[:limit]):
            url = _url(link.get("href", ""))
            if not url:
                continue
            snippet = snippets[index].get_text(" ", strip=True) if index < len(snippets) else ""
            results.append(
                {"title": link.get_text(" ", strip=True), "url": url, "snippet": snippet}
            )
        return results
    except httpx.HTTPError:
        return []


def _sources(results: list[dict[str, str]]) -> str:
    lines = [f"{index}. {item['title']} — {item['url']}" for index, item in enumerate(results, 1)]
    return "Источники:\n" + "\n".join(lines)


async def answer(question: str, results: list[dict[str, str]]) -> str:
    context = "\n\n".join(
        f"[{index}] {item['title']}\n{item['snippet']}\n{item['url']}"
        for index, item in enumerate(results, 1)
    )
    try:
        text = await llm.chat(
            [
                {
                    "role": "system",
                    "content": (
                        ANSWER_STYLE
                        + " Ответь на вопрос по выдержкам из поиска. Опирайся в первую очередь "
                        "на них, ссылайся номерами [1], [2]. Если выдержки не отвечают — скажи "
                        "прямо, что нашлось, и не выдумывай. В конце не пересказывай источники."
                    ),
                },
                {"role": "user", "content": f"Выдержки:\n{context}\n\nВопрос: {question}"},
            ],
            model=settings.llm_answer_model,
            max_tokens=1500,
        )
    except llm.LLMError:
        best = results[0]
        return f"{best['snippet']}\n\n{_sources(results)}"
    return f"{text}\n\n{_sources(results)}"
