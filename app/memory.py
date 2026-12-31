from datetime import date

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app import embeddings, llm
from app.models import Chunk, ChunkVector, Document, Entity, Fact, Measurement
from app.prompts import ANSWER_STYLE

CHUNK_SIZE = 800
CHUNK_OVERLAP = 100


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text on sentence/paragraph boundaries with a small overlap."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= size:
        return [text]

    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            cut = max(text.rfind("\n", start, end), text.rfind(". ", start, end))
            if cut > start + size // 2:
                end = cut + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= len(text):
            break
        start = max(end - overlap, start + 1)
    return chunks


async def index_document(session: AsyncSession, document: Document) -> None:
    """Re-index a document idempotently: old chunks are replaced, not duplicated."""
    await session.execute(delete(Chunk).where(Chunk.document_id == document.id))
    parts = chunk_text(document.raw_text or "")
    if not parts:
        return
    chunks = [
        Chunk(document_id=document.id, user_id=document.user_id, content=part)
        for part in parts
    ]
    session.add_all(chunks)
    await session.flush()
    vectors = await embeddings.embed(parts)
    if vectors and len(vectors) == len(chunks):
        for chunk, vector in zip(chunks, vectors):
            session.add(
                ChunkVector(chunk_id=chunk.id, user_id=document.user_id, embedding=vector)
            )


def merge_chunks(keyword: list[Chunk], semantic: list[Chunk], limit: int) -> list[Chunk]:
    """Точные совпадения идут первыми, смысловые добивают выдачу без дублей."""
    seen = {chunk.id for chunk in keyword}
    return (keyword + [chunk for chunk in semantic if chunk.id not in seen])[:limit]


async def search_chunks(
    session: AsyncSession, user_id: int, query: str, limit: int = 8
) -> list[Chunk]:
    tsquery = func.plainto_tsquery("russian", query)
    stmt = (
        select(Chunk)
        .where(Chunk.user_id == user_id, Chunk.tsv.op("@@")(tsquery))
        .order_by(func.ts_rank(Chunk.tsv, tsquery).desc())
        .limit(limit)
    )
    keyword = list((await session.scalars(stmt)).all())

    query_vectors = await embeddings.embed([query])
    if not query_vectors:
        return keyword
    candidates = (
        await session.execute(
            select(ChunkVector.chunk_id, ChunkVector.embedding).where(
                ChunkVector.user_id == user_id
            )
        )
    ).all()
    scored = sorted(
        ((embeddings.cosine(query_vectors[0], vector), chunk_id) for chunk_id, vector in candidates),
        reverse=True,
    )
    best = [
        chunk_id
        for score, chunk_id in scored[: limit * 2]
        if score >= embeddings.MIN_SIMILARITY
    ]
    if not best:
        return keyword
    found = list((await session.scalars(select(Chunk).where(Chunk.id.in_(best)))).all())
    order = {chunk_id: index for index, chunk_id in enumerate(best)}
    found.sort(key=lambda chunk: order[chunk.id])
    return merge_chunks(keyword, found, limit)


async def active_facts(session: AsyncSession, user_id: int, limit: int = 30) -> list[Fact]:
    stmt = (
        select(Fact)
        .where(Fact.user_id == user_id, Fact.superseded_at.is_(None))
        .order_by(Fact.created_at.desc())
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def entities(session: AsyncSession, user_id: int, limit: int = 50) -> list[Entity]:
    stmt = (
        select(Entity)
        .where(Entity.user_id == user_id)
        .order_by(Entity.kind, Entity.name)
        .limit(limit)
    )
    return list((await session.scalars(stmt)).all())


async def backfill_vectors(session: AsyncSession, user_id: int) -> int:
    """Досчитать эмбеддинги для старых фрагментов (разово после включения поиска)."""
    rows = (
        await session.scalars(
            select(Chunk)
            .outerjoin(ChunkVector, ChunkVector.chunk_id == Chunk.id)
            .where(Chunk.user_id == user_id, ChunkVector.chunk_id.is_(None))
        )
    ).all()
    saved = 0
    for start in range(0, len(rows), 32):
        batch = list(rows[start : start + 32])
        vectors = await embeddings.embed([chunk.content for chunk in batch])
        if not vectors or len(vectors) != len(batch):
            continue
        for chunk, vector in zip(batch, vectors):
            session.add(ChunkVector(chunk_id=chunk.id, user_id=user_id, embedding=vector))
            saved += 1
        await session.commit()
    return saved


async def latest_metrics(session: AsyncSession, user_id: int, limit: int = 15) -> list[str]:
    rows = (
        await session.execute(
            select(
                Measurement.name, Measurement.value, Measurement.unit, Measurement.measured_at
            )
            .where(Measurement.user_id == user_id)
            .distinct(Measurement.name)
            .order_by(Measurement.name, Measurement.measured_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        f"{name}: {value:g} {unit or ''} ({day:%d.%m})".replace("  ", " ").strip()
        for name, value, unit, day in rows
        if value is not None
    ]


async def recent_dialogue(
    session: AsyncSession, user_id: int, limit: int = 6
) -> list[tuple[str, str]]:
    """Последние пары «вопрос — ответ»: без них уточнения вроде «а аст?» теряют смысл."""
    rows = (
        await session.scalars(
            select(Document)
            .where(Document.user_id == user_id, Document.kind == "note")
            .order_by(Document.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [(row.summary or "", row.raw_text or "") for row in reversed(list(rows))]


async def recent_documents(session: AsyncSession, user_id: int, limit: int = 3) -> list[str]:
    rows = (
        await session.scalars(
            select(Document.summary)
            .where(
                Document.user_id == user_id,
                Document.summary.is_not(None),
                Document.kind != "note",
            )
            .order_by(Document.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [row for row in rows if row]


async def ask(session: AsyncSession, user_id: int, question: str) -> tuple[str, list[Document]]:
    facts = await active_facts(session, user_id)
    objects = await entities(session, user_id)
    chunks = await search_chunks(session, user_id, question)
    history = await recent_dialogue(session, user_id)
    recent = await recent_documents(session, user_id)
    names = await latest_metrics(session, user_id)

    profile = "\n".join(f"- {fact.key}: {fact.value}" for fact in facts) or "—"
    objects_block = "\n".join(
        f"- {entity.kind} «{entity.name}»: "
        + ", ".join(f"{key}={value}" for key, value in (entity.attributes or {}).items())
        for entity in objects
    ) or "—"
    context = "\n\n".join(
        f"[{index}] {chunk.content}" for index, chunk in enumerate(chunks, start=1)
    ) or "—"
    history_block = "\n".join(
        f"Пользователь: {q[:300]}\nТы: {a[:400]}" for q, a in history if q
    ) or "—"
    documents_block = "\n".join(f"- {item[:300]}" for item in recent) or "—"

    answer = await llm.chat(
        [
            {
                "role": "system",
                "content": (
                    ANSWER_STYLE
                    + " Ты личный ассистент пользователя. Если вопрос о личных данных "
                    "(здоровье, документы, питомцы, вещи) — опирайся на профиль, объекты, "
                    "показатели и фрагменты документов и не выдумывай. Если таких данных нет, "
                    "честно скажи об этом. Если вопрос общий (правила, нормативы, факты, спорт, "
                    "техника) — отвечай из своих знаний, не притворяясь, что это из памяти. "
                    "Короткое уточнение («а аст?», «а сколько?») относится к предыдущему "
                    "сообщению или документу — используй недавний диалог. "
                    "Ты умеешь ставить напоминания, записывать измерения, вести память и вести "
                    "уход за растениями — не говори, что это невозможно. "
                    f"Сегодня {date.today():%Y-%m-%d}."
                ),
            },
            {
                "role": "user",
                "content": (
                    f"Профиль:\n{profile}\n\nОбъекты:\n{objects_block}\n\n"
                    f"Показатели в памяти (последние): {', '.join(names) or '—'}\n\n"
                    f"Недавний диалог:\n{history_block}\n\n"
                    f"Последние документы:\n{documents_block}\n\n"
                    f"Фрагменты документов:\n{context}\n\nВопрос: {question}"
                ),
            },
        ],
        max_tokens=1500,
    )

    documents: list[Document] = []
    if chunks:
        ids = {chunk.document_id for chunk in chunks}
        found = await session.scalars(select(Document).where(Document.id.in_(ids)))
        documents = list(found.all())
    return answer, documents
