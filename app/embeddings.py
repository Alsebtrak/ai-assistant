"""Эмбеддинги для смыслового поиска (bge-m3 через OpenCode)."""

import httpx

from app.config import settings

URL = "https://opencode.ai/inference/openai/v1/embeddings"
BATCH = 32
MIN_SIMILARITY = 0.5


async def embed(texts: list[str]) -> list[list[float]] | None:
    if not texts or not settings.llm_api_key:
        return None
    result: list[list[float]] = []
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            for start in range(0, len(texts), BATCH):
                response = await client.post(
                    URL,
                    headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                    json={
                        "model": settings.embedding_model,
                        "input": texts[start : start + BATCH],
                    },
                )
                if response.status_code != 200:
                    return None
                result.extend(item["embedding"] for item in response.json()["data"])
    except (httpx.HTTPError, KeyError, ValueError):
        return None
    return result


def cosine(left: list[float], right: list[float]) -> float:
    dot = sum(a * b for a, b in zip(left, right))
    norm = (sum(a * a for a in left) ** 0.5) * (sum(b * b for b in right) ** 0.5)
    return dot / norm if norm else 0.0
