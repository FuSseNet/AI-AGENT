"""Explicit long-term notes with real embeddings and PostgreSQL cosine search.

No model download, automatic extraction, synthetic vectors or backend fallback.
The caller supplies an embedding adapter using the application's model gateway.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import math
from typing import Protocol
from uuid import uuid4

from .storage import PostgresStore, checked_text
from .telemetry import span


class MemoryError(RuntimeError):
    pass


class MemoryUnavailable(MemoryError):
    pass


class EmbeddingProvider(Protocol):
    def embed(self, texts: list[str]) -> list[list[float]]: ...


@dataclass(frozen=True)
class MemoryItem:
    id: str
    owner_id: str
    text: str
    source: str
    model_id: str
    dimensions: int
    created_at: datetime


@dataclass(frozen=True)
class MemoryHit:
    item: MemoryItem
    score: float

    @property
    def text(self) -> str:
        return self.item.text


class MemoryRepository(Protocol):
    def has_notes(self, owner_id: str, model_id: str) -> bool: ...

    def put(self, owner_id: str, text: str, source: str, model_id: str,
            vector: list[float]) -> MemoryItem: ...

    def search(self, owner_id: str, model_id: str, vector: list[float],
               limit: int) -> list[MemoryHit]: ...


def _item(row: dict) -> MemoryItem:
    return MemoryItem(str(row["id"]), row["owner_id"], row["body"], row["source"],
                      row["embedding_model"], row["dimensions"], row["created_at"])


def _vector(raw: object) -> list[float]:
    if not isinstance(raw, list) or not 1 <= len(raw) <= 4096:
        raise MemoryError("Эмбеддинг должен иметь от 1 до 4096 координат.")
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in raw):
        raise MemoryError("Эмбеддинг содержит недопустимые координаты.")
    try:
        vector = [float(v) for v in raw]
    except (OverflowError, ValueError):
        raise MemoryError("Эмбеддинг содержит недопустимые координаты.") from None
    if any(not math.isfinite(v) for v in vector):
        raise MemoryError("Эмбеддинг содержит недопустимые координаты.")
    norm = math.hypot(*vector)
    if not math.isfinite(norm) or norm == 0:
        raise MemoryError("Для cosine search нужен конечный ненулевой вектор.")
    # pgvector uses float32; normalization also avoids overflow when converting.
    return [v / norm for v in vector]


def _literal(vector: list[float]) -> str:
    # A query parameter, never interpolated into the SQL statement.
    return "[" + ",".join(repr(value) for value in vector) + "]"


class PostgresMemoryRepository:
    def __init__(self, store: PostgresStore):
        self.store = store

    def has_notes(self, owner_id: str, model_id: str) -> bool:
        with self.store.connection() as conn:
            row = conn.execute("SELECT EXISTS(SELECT 1 FROM assistant_lab.memories "
                               "WHERE owner_id=%s AND embedding_model=%s) AS present",
                               (owner_id, model_id)).fetchone()
        return bool(row["present"])

    def put(self, owner_id: str, text: str, source: str, model_id: str,
            vector: list[float]) -> MemoryItem:
        with self.store.connection() as conn:
            row = conn.execute(
                "INSERT INTO assistant_lab.memories(id,owner_id,body,source,embedding_model,dimensions,embedding) "
                "VALUES(%s::uuid,%s,%s,%s,%s,%s,%s::public.vector) RETURNING "
                "id,owner_id,body,source,embedding_model,dimensions,created_at",
                (str(uuid4()), owner_id, text, source, model_id, len(vector), _literal(vector)),
            ).fetchone()
        return _item(row)

    def search(self, owner_id: str, model_id: str, vector: list[float],
               limit: int) -> list[MemoryHit]:
        # Materialize the exact scope before applying distance. This prevents
        # comparisons against another owner's vectors or incompatible dimensions.
        with self.store.connection() as conn:
            rows = conn.execute(
                "WITH matching AS MATERIALIZED ("
                "SELECT * FROM assistant_lab.memories WHERE owner_id=%s "
                "AND embedding_model=%s AND dimensions=%s) "
                "SELECT id,owner_id,body,source,embedding_model,dimensions,created_at,"
                "1-(embedding <=> %s::public.vector) AS score FROM matching "
                "ORDER BY embedding <=> %s::public.vector,id LIMIT %s",
                (owner_id, model_id, len(vector), _literal(vector), _literal(vector), limit),
            ).fetchall()
        return [MemoryHit(_item(row), float(row["score"])) for row in rows]


class MemoryService:
    def __init__(self, store: PostgresStore | None, embedder: EmbeddingProvider | None,
                 model_id: str, *, repository: MemoryRepository | None = None,
                 query_embedder: EmbeddingProvider | None = None):
        self.model_id = checked_text(model_id, "Модель эмбеддингов", 256)
        self.embedder = embedder
        self.query_embedder = query_embedder if query_embedder is not None else embedder
        if repository is None and store is None:
            raise MemoryError("Нужно настроить PostgreSQL-хранилище памяти.")
        self.repository = repository if repository is not None else PostgresMemoryRepository(store)

    def has_notes(self, owner_id: str) -> bool:
        return self.repository.has_notes(checked_text(owner_id, "Владелец", 256), self.model_id)

    def _embed(self, text: str, *, query: bool = False) -> list[float]:
        provider = self.query_embedder if query else self.embedder
        if provider is None:
            raise MemoryUnavailable("Backend эмбеддингов не настроен; память недоступна.")
        try:
            raw = provider.embed([text])
        except Exception:
            raise MemoryUnavailable("Backend эмбеддингов не выполнил запрос.") from None
        if not isinstance(raw, list) or len(raw) != 1:
            raise MemoryError("Backend вернул неверное число эмбеддингов.")
        return _vector(raw[0])

    def remember(self, owner_id: str, text: str, source: str = "owner") -> MemoryItem:
        with span("memory.remember", attributes={"model": self.model_id}) as trace:
            result = self._remember(owner_id, text, source)
            trace.set(count=1)
            trace.set_status("completed")
            return result

    def _remember(self, owner_id: str, text: str, source: str = "owner") -> MemoryItem:
        owner_id = checked_text(owner_id, "Владелец", 256)
        text = checked_text(text, "Заметка", 16_384)
        source = checked_text(source, "Источник", 2048)
        vector = self._embed(text)
        return self.repository.put(owner_id, text, source, self.model_id, vector)

    def recall(self, owner_id: str, query: str, limit: int = 5) -> list[MemoryHit]:
        with span("memory.recall", kind="RETRIEVER", attributes={"model": self.model_id}) as trace:
            result = self._recall(owner_id, query, limit)
            trace.set(count=len(result))
            trace.set_status("completed")
            return result

    def _recall(self, owner_id: str, query: str, limit: int = 5) -> list[MemoryHit]:
        owner_id = checked_text(owner_id, "Владелец", 256)
        query = checked_text(query, "Запрос памяти", 8192)
        if type(limit) is not int or not 1 <= limit <= 50:
            raise MemoryError("Лимит результатов памяти должен быть от 1 до 50.")
        return self.repository.search(owner_id, self.model_id, self._embed(query, query=True), limit)
