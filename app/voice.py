"""Распознавание голосовых: ffmpeg в WAV + Gemini через тот же LLM-ключ."""

import asyncio
import base64

import httpx

from app.config import settings

URL = "https://opencode.ai/inference/google/v1beta/models/{model}:generateContent"
PROMPT = "Распознай русскую речь дословно. Верни только текст без пояснений и кавычек."


async def _to_wav(data: bytes) -> bytes | None:
    try:
        process = await asyncio.create_subprocess_exec(
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            "pipe:0",
            "-ar",
            "16000",
            "-ac",
            "1",
            "-f",
            "wav",
            "pipe:1",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        output, _ = await asyncio.wait_for(process.communicate(data), timeout=60)
        return output or None
    except (TimeoutError, OSError):
        return None


async def transcribe(data: bytes) -> str | None:
    if not settings.llm_api_key:
        return None
    wav = await _to_wav(data)
    if not wav:
        return None
    body = {
        "contents": [
            {
                "parts": [
                    {"text": PROMPT},
                    {
                        "inline_data": {
                            "mime_type": "audio/wav",
                            "data": base64.b64encode(wav).decode(),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {"temperature": 0},
    }
    try:
        async with httpx.AsyncClient(timeout=120) as client:
            response = await client.post(
                URL.format(model=settings.voice_model),
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
                json=body,
            )
    except httpx.HTTPError:
        return None
    if response.status_code != 200:
        return None
    try:
        text = response.json()["candidates"][0]["content"]["parts"][0]["text"]
    except (KeyError, IndexError, ValueError):
        return None
    return text.strip() or None
