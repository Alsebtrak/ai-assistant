"""Портал в нейросеть: свободные вопросы, не попавшие ни в один сервис."""

from app import llm, web
from app.config import settings
from app.prompts import ANSWER_STYLE

SYSTEM = (
    ANSWER_STYLE
    + " Ты универсальный ассистент в Telegram. Отвечай как хорошая нейросеть: по делу, "
    "с примерами, можешь объяснять, писать код, считать, разбирать термины и устройства. "
    "Если вопрос про свежие события или конкретный сервис (whois, домены, цены, версии) — "
    "опирайся на выдержки поиска ниже и ссылайся номерами [1], [2]. Если данных нет — скажи, "
    "что именно не проверено, вместо выдумывания."
)


async def ask_general(question: str) -> str:
    results = await web.search(question) if len(question) >= 12 else []
    if results:
        return await web.answer(question, results)
    return await llm.chat(
        [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": question},
        ],
        model=settings.llm_answer_model,
        max_tokens=2000,
    )
