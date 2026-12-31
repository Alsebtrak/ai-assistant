"""Распознавание растения и оценка состояния по фото через vision-модель."""

import base64
import io
import math
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps, UnidentifiedImageError

from app import llm, plants
from app.config import settings
from app.extract import parse_json

TRENDS = {"better", "same", "worse"}
CONFIDENCE = {"high", "medium", "low"}


def _data_url(image: tuple[bytes, str]) -> str:
    data, mime = image
    return f"data:{mime};base64,{base64.b64encode(data).decode()}"


def build_reference_sheet(
    items: list[tuple[str, bytes]], tile: int = 220, cols: int = 5
) -> bytes | None:
    """Коллаж эталонных фото растений: плитки подписаны кодами P01, P02, ..."""
    if not items:
        return None
    cols = min(cols, len(items))
    rows = (len(items) + cols - 1) // cols
    label = 26
    sheet = Image.new("RGB", (cols * tile, rows * (tile + label)), "white")
    draw = ImageDraw.Draw(sheet)
    try:
        font = ImageFont.load_default(size=20)
    except TypeError:
        font = ImageFont.load_default()
    for index, (code, data) in enumerate(items):
        try:
            with Image.open(io.BytesIO(data)) as source:
                image = ImageOps.fit(source.convert("RGB"), (tile, tile))
        except (OSError, ValueError, UnidentifiedImageError):
            image = Image.new("RGB", (tile, tile), (230, 230, 230))
        x = (index % cols) * tile
        y = (index // cols) * (tile + label)
        sheet.paste(image, (x, y))
        draw.text((x + 6, y + tile + 3), code, fill="black", font=font)
    out = io.BytesIO()
    sheet.save(out, format="JPEG", quality=85)
    return out.getvalue()


def _analyze_system(known_text: str, has_previous: bool, has_sheet: bool = False) -> str:
    profiles = ", ".join(plants.PLAN["profiles"].keys())
    compare = (
        "Фото 1 — прошлое состояние, фото 2 — текущее: trend = better|same|worse."
        if has_previous
        else "Прошлого фото нет: trend = first."
    )
    sheet_note = (
        "На коллаже — эталонные фото твоих известных растений, каждая плитка подписана "
        "кодом. Сравни растение на текущем фото с плитками коллажа и выбирай "
        "existing_code/candidates по внешнему виду, а не только по названию.\n"
        if has_sheet
        else ""
    )
    return (
        "Ты помогаешь следить за комнатными растениями. На фото — растение владельца.\n"
        "Известные растения (код: название):\n"
        f"{known_text}\n\n"
        + sheet_note
        + "existing_code указывай только если уверен, что на фото тот же вид и сорт; при "
        "малейшем сомнении ставь null. В candidates перечисли до 4 кодов только реально "
        "похожих известных растений (тот же род или похожая форма листьев), даже если "
        "выбрал existing_code; не добавляй неподходящие растения.\n"
        "Поля name (вид по-русски и латынь), confidence, care, profile и rules заполняй "
        "всегда по растению на фото. profile — из "
        f"[{profiles}] или null; rules по образцу:\n"
        '{"dry_depth_cm": 2.5, "interval": {"summer": 6, "winter": 9}, '
        '"water": "как поливать", "never": "чего нельзя", "humidity": "влажность", '
        '"feed": {"dose": 0.5, "every_days": 30, "months": [3,4,5,6,7,8,9]}, '
        '"trigger_only": false, "months_allowed": []}\n'
        "interval — дни между поливами летом и зимой; dry_depth_cm — на какую глубину должен "
        "просохнуть грунт (99 — полностью); trigger_only/months_allowed — только для полива "
        "по триггеру.\n"
        "Оцени состояние растения по листьям и грунту. " + compare + "\n"
        "recommendations — что сделать или изменить в уходе, 1–2 предложения. "
        "Ответ — только JSON без markdown:\n"
        '{"existing_code": "P04" или null, "candidates": ["P01", "P16"], '
        '"name": "...", "confidence": "high|medium|low", '
        '"care": "...", "profile": "...", "rules": {...}, "assessment": "...", '
        '"trend": "better|same|worse|first", "issues": ["..."], "recommendations": "..."}'
    )


def _number(value: Any, default: float, low: float, high: float) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        result = default
    if not math.isfinite(result):
        result = default
    return max(low, min(high, result))


def _int(value: Any, default: int, low: int, high: int) -> int:
    return round(_number(value, float(default), low, high))


def _months(value: Any) -> list[int]:
    if not isinstance(value, list):
        return []
    result = set()
    for item in value:
        try:
            month = int(item)
        except (TypeError, ValueError):
            continue
        if 1 <= month <= 12:
            result.add(month)
    return sorted(result)


def normalize_rules(raw: Any, profile: str | None) -> dict:
    """Приводит правила ухода от модели к виду, который понимает plants.py."""
    raw = raw if isinstance(raw, dict) else {}
    base = plants.PLAN["profiles"].get(profile or "", plants.PLAN["profiles"]["unknown"])
    interval = raw.get("interval") if isinstance(raw.get("interval"), dict) else {}
    base_interval = base.get("interval") or {}
    base_months = _months(base.get("months_allowed"))
    months_allowed = _months(raw.get("months_allowed")) or base_months
    trigger_only = bool((raw.get("trigger_only") or base.get("trigger_only")) and months_allowed)
    rules: dict[str, Any] = {
        "dry_depth_cm": _number(
            raw.get("dry_depth_cm"), float(base.get("dry_depth_cm", 3)), 0, 99
        ),
        "interval": {
            "summer": 0
            if trigger_only
            else _int(interval.get("summer"), int(base_interval.get("summer", 7)), 1, 365),
            "winter": 0
            if trigger_only
            else _int(interval.get("winter"), int(base_interval.get("winter", 10)), 1, 365),
        },
        "water": str(raw.get("water") or base.get("water") or "")[:500],
        "never": str(raw.get("never") or base.get("never") or "")[:500],
    }
    if trigger_only:
        rules["trigger_only"] = True
        rules["months_allowed"] = months_allowed
    humidity = raw.get("humidity") or base.get("humidity")
    if humidity:
        rules["humidity"] = str(humidity)[:300]
    feed_raw = raw.get("feed") if isinstance(raw.get("feed"), dict) else {}
    base_feed = base.get("feed") if isinstance(base.get("feed"), dict) else {}
    if feed_raw or base_feed:
        dose = _number(feed_raw.get("dose", base_feed.get("dose", 0)), 0, 0, 1)
        if dose > 0:
            every = _int(feed_raw.get("every_days"), int(base_feed.get("every_days", 30)), 1, 365)
            months = _months(feed_raw.get("months")) or _months(base_feed.get("months"))
            rules["feed"] = {"dose": dose, "every_days": every, "months": months}
    return rules


def _clean_check(data: dict, has_previous: bool) -> dict:
    trend = str(data.get("trend") or "").lower()
    if not has_previous:
        trend = "first"
    elif trend not in TRENDS:
        trend = "same"
    issues_raw = data.get("issues")
    issues = (
        [str(item).strip()[:300] for item in issues_raw if str(item).strip()][:8]
        if isinstance(issues_raw, list)
        else []
    )
    return {
        "trend": trend,
        "assessment": str(data.get("assessment") or "").strip()[:1500],
        "recommendations": str(data.get("recommendations") or "").strip()[:1500],
        "issues": issues,
    }


def parse_analysis(raw: str, known_codes: list[str], has_previous: bool = False) -> dict:
    data = parse_json(raw)
    if not isinstance(data, dict):
        data = {}
    known = {code.upper(): code for code in known_codes}
    existing = known.get(str(data.get("existing_code") or "").strip().upper())
    raw_candidates = data.get("candidates")
    candidates: list[str] = []
    if isinstance(raw_candidates, list):
        for item in raw_candidates:
            code = known.get(str(item).strip().upper())
            if code and code != existing and code not in candidates:
                candidates.append(code)
    if existing:
        candidates = [existing, *candidates[:3]]
    profile = str(data.get("profile") or "")
    if profile not in plants.PLAN["profiles"]:
        profile = "unknown"
    confidence = str(data.get("confidence") or "").lower()
    if confidence not in CONFIDENCE:
        confidence = "medium"
    return {
        "existing_code": existing,
        "candidates": candidates[:4],
        "name": str(data.get("name") or "Новое растение").strip()[:200],
        "profile": profile,
        "confidence": confidence,
        "care": str(data.get("care") or "").strip()[:1000],
        "rules": normalize_rules(data.get("rules"), profile if profile != "unknown" else None),
        **_clean_check(data, has_previous),
    }


def parse_assessment(raw: str) -> dict:
    data = parse_json(raw)
    return _clean_check(data if isinstance(data, dict) else {}, has_previous=True)


async def analyze(
    known: list[tuple[str, str]],
    current: tuple[bytes, str],
    previous: tuple[bytes, str] | None = None,
    sheet: bytes | None = None,
) -> dict:
    known_text = "\n".join(f"{code}: {name}" for code, name in known) or "—"
    content: list[dict[str, Any]] = []
    if previous:
        content.append({"type": "text", "text": "Фото 1 — прошлое состояние растения:"})
        content.append({"type": "image_url", "image_url": {"url": _data_url(previous)}})
        content.append({"type": "text", "text": "Фото 2 — текущее состояние растения:"})
    else:
        content.append({"type": "text", "text": "Фото растения:"})
    content.append({"type": "image_url", "image_url": {"url": _data_url(current)}})
    if sheet:
        content.append(
            {"type": "text", "text": "Коллаж эталонных фото твоих растений (подписи — коды):"}
        )
        content.append(
            {"type": "image_url", "image_url": {"url": _data_url((sheet, "image/jpeg"))}}
        )
    raw = await llm.chat(
        [
            {
                "role": "system",
                "content": _analyze_system(known_text, bool(previous), bool(sheet)),
            },
            {"role": "user", "content": content},
        ],
        model=settings.llm_vision_model,
        max_tokens=2000,
    )
    return parse_analysis(
        raw, [code for code, _ in known], has_previous=previous is not None
    )


async def assess(
    name: str,
    current: tuple[bytes, str],
    previous: tuple[bytes, str],
    care: str = "",
) -> dict:
    content: list[dict[str, Any]] = [
        {"type": "text", "text": "Фото 1 — прошлое состояние растения:"},
        {"type": "image_url", "image_url": {"url": _data_url(previous)}},
        {"type": "text", "text": "Фото 2 — текущее состояние растения:"},
        {"type": "image_url", "image_url": {"url": _data_url(current)}},
    ]
    context = f" Текущий уход: {care}." if care else ""
    raw = await llm.chat(
        [
            {
                "role": "system",
                "content": (
                    f"Ты следишь за состоянием комнатного растения «{name}».{context} Сравни "
                    "прошлое фото (1) и текущее (2): стало лучше, так же или хуже, что видно, "
                    "какие есть проблемы и что стоит изменить в уходе. Ответ — только JSON: "
                    '{"trend": "better|same|worse", "assessment": "...", "issues": ["..."], '
                    '"recommendations": "..."}'
                ),
            },
            {"role": "user", "content": content},
        ],
        model=settings.llm_vision_model,
        max_tokens=1200,
    )
    return parse_assessment(raw)
