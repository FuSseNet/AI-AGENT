"""PostgreSQL persistence for the application; psycopg is an optional dependency.

No SQLite or in-memory fallback: a missing driver/database is an explicit error.
The infrastructure administrator installs pgvector; the application owns only
its assistant_lab schema and its own migrations.
"""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
import json
import math
from typing import Any, Iterator
from uuid import UUID, uuid4

from .activity import ActivityBusy
from .config import ConfigError
from .idle_state import GROWTH_DDL, IDLE_DDL, IdleProjectState
from .providers import ModelError


class StorageError(RuntimeError):
    """Safe persistence error whose text never includes a connection string."""


class StorageUnavailable(StorageError):
    pass


@dataclass(frozen=True)
class Conversation:
    id: str
    owner_id: str
    created_at: datetime


@dataclass(frozen=True)
class Task:
    id: str
    owner_id: str
    conversation_id: str
    goal: str
    status: str
    run_id: str | None
    metadata: dict
    result: dict | None
    error_code: str | None
    created_at: datetime
    updated_at: datetime
    input_text: str | None = None
    input_revision: int = 0
    heartbeat_at: datetime | None = None
    lease_expires_at: datetime | None = None
    cancel_requested_at: datetime | None = None


_STATES = frozenset({"queued", "running", "waiting_input", "waiting_approval",
                     "completed", "failed", "canceled", "interrupted"})
_FINAL_STATES = _STATES - {"queued", "running"}
_USAGE_FIELDS = frozenset({"model", "request_id", "status", "duration_ms",
                           "input_tokens", "output_tokens", "total_tokens", "purpose",
                           "reserved_tokens", "usage_known"})
_MAX_TEXT = 65_536
_IDLE_LOCK_NAMESPACE = 724816204
_IDLE_PROJECT_NAMESPACE = 724816205
SCHEMA_VERSION = 3


def checked_text(value: object, name: str, max_bytes: int = _MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip():
        raise StorageError(f"{name}: нужен непустой текст.")
    try:
        if len(value.encode("utf-8", errors="strict")) > max_bytes or "\x00" in value:
            raise StorageError(f"{name}: текст превышает лимит или содержит NUL.")
    except UnicodeError:
        raise StorageError(f"{name}: некорректный Unicode.") from None
    return value


def checked_id(value: object) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        raise StorageError("Некорректный идентификатор.") from None


def _json(value: object, max_bytes: int = _MAX_TEXT) -> str:
    try:
        result = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        if len(result.encode("utf-8")) > max_bytes or "\\u0000" in result:
            raise ValueError()
        return result
    except (ValueError, TypeError, UnicodeError, RecursionError):
        raise StorageError("Данные не являются допустимым JSON в пределах лимита.") from None


def _owner(owner_id: str) -> str:
    return checked_text(owner_id, "Владелец", 256)


def _conversation(row: dict) -> Conversation:
    return Conversation(str(row["id"]), row["owner_id"], row["created_at"])


def _task(row: dict) -> Task:
    return Task(str(row["id"]), row["owner_id"], str(row["conversation_id"]),
                row["goal"], row["status"], str(row["run_id"]) if row["run_id"] else None,
                row["metadata"], row["result"], row["error_code"],
                row["created_at"], row["updated_at"], row.get("input_text"), row.get("input_revision", 0),
                row.get("heartbeat_at"), row.get("lease_expires_at"), row.get("cancel_requested_at"))


def _lease_seconds(value: int) -> int:
    if type(value) is not int or not 2 <= value <= 3600:
        raise StorageError("Lease задачи должна быть от 2 до 3600 секунд.")
    return value


_RUN_LOCK_SALT = 921724816203


class RunGuard:
    """The original session must stay alive; checking never reconnects."""
    def __init__(self, connection: Any, acquired: bool):
        self._connection, self._acquired = connection, acquired

    def __bool__(self) -> bool:
        return self._acquired

    def check(self) -> None:
        if not self._acquired:
            raise StorageError("Попытка уже принадлежит другому исполнителю.")
        try:
            if self._connection.closed:
                raise StorageError("Соединение блокировки попытки потеряно.")
            self._connection.execute("SELECT 1")
        except StorageError:
            raise
        except Exception:
            raise StorageUnavailable("Соединение блокировки попытки потеряно.") from None


_DDL = (
    "CREATE SCHEMA IF NOT EXISTS assistant_lab",
    """CREATE TABLE IF NOT EXISTS assistant_lab.integration_credentials (
           owner_id text NOT NULL, provider text NOT NULL, version bigint NOT NULL DEFAULT 0,
           encrypted_credentials text, updated_at timestamptz NOT NULL DEFAULT now(),
           PRIMARY KEY(owner_id,provider))""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.schema_version (
           version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.conversations (
           id uuid PRIMARY KEY, owner_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
           next_sequence bigint NOT NULL DEFAULT 0, UNIQUE(id, owner_id))""",
    "ALTER TABLE assistant_lab.conversations ADD COLUMN IF NOT EXISTS title text",
    """CREATE TABLE IF NOT EXISTS assistant_lab.attachments (
        id uuid PRIMARY KEY, owner_id text NOT NULL, conversation_id uuid NOT NULL, name text NOT NULL,
        digest text NOT NULL, body bytea NOT NULL, UNIQUE(conversation_id,name,digest),
        FOREIGN KEY(conversation_id,owner_id) REFERENCES assistant_lab.conversations(id,owner_id) ON DELETE CASCADE)""",
    """ALTER TABLE assistant_lab.conversations ADD COLUMN IF NOT EXISTS snapshot_id text,
           ADD COLUMN IF NOT EXISTS snapshot_revision bigint NOT NULL DEFAULT 0""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.reminders (
           id uuid PRIMARY KEY, owner_id text NOT NULL, conversation_id uuid NOT NULL,
           due_at timestamptz NOT NULL, time_zone text NOT NULL, body text NOT NULL,
           queued_at timestamptz,
           FOREIGN KEY(conversation_id,owner_id) REFERENCES assistant_lab.conversations(id,owner_id)
           ON DELETE CASCADE)""",
    """ALTER TABLE assistant_lab.reminders ADD COLUMN IF NOT EXISTS recurrence text NOT NULL
           DEFAULT 'once' CHECK (recurrence IN ('once','hourly','daily','weekly'))""",
    """CREATE INDEX IF NOT EXISTS reminders_due ON assistant_lab.reminders(owner_id,due_at)
           WHERE queued_at IS NULL""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.tasks (
           id uuid PRIMARY KEY, owner_id text NOT NULL, conversation_id uuid NOT NULL,
           goal text NOT NULL, status text NOT NULL CHECK(status IN
             ('queued','running','waiting_input','waiting_approval','completed','failed','canceled','interrupted')),
           run_id uuid, metadata jsonb NOT NULL DEFAULT '{}'::jsonb, result jsonb, error_code text,
           created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
           FOREIGN KEY(conversation_id,owner_id) REFERENCES assistant_lab.conversations(id,owner_id),
           UNIQUE(id,owner_id))""",
    """CREATE INDEX IF NOT EXISTS task_queue ON assistant_lab.tasks(status,created_at,id)""",
    "ALTER TABLE assistant_lab.tasks ADD COLUMN IF NOT EXISTS input_text text",
    "ALTER TABLE assistant_lab.tasks ADD COLUMN IF NOT EXISTS input_revision integer NOT NULL DEFAULT 0",
    "ALTER TABLE assistant_lab.tasks ADD COLUMN IF NOT EXISTS heartbeat_at timestamptz",
    "ALTER TABLE assistant_lab.tasks ADD COLUMN IF NOT EXISTS lease_expires_at timestamptz",
    "ALTER TABLE assistant_lab.tasks ADD COLUMN IF NOT EXISTS cancel_requested_at timestamptz",
    """CREATE TABLE IF NOT EXISTS assistant_lab.task_inputs (
           task_id uuid NOT NULL, owner_id text NOT NULL, revision integer NOT NULL CHECK(revision BETWEEN 1 AND 8),
           question text NOT NULL, answer text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
           PRIMARY KEY(task_id,revision),
           FOREIGN KEY(task_id,owner_id) REFERENCES assistant_lab.tasks(id,owner_id) ON DELETE CASCADE)""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.runs (
           id uuid PRIMARY KEY, task_id uuid NOT NULL, owner_id text NOT NULL,
           started_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
           status text NOT NULL, error_code text,
           FOREIGN KEY(task_id,owner_id) REFERENCES assistant_lab.tasks(id,owner_id),
           UNIQUE(id,task_id,owner_id))""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.messages (
           conversation_id uuid NOT NULL, owner_id text NOT NULL, sequence bigint NOT NULL,
           role text NOT NULL CHECK(role IN ('user','assistant','tool')), content text,
           extra jsonb NOT NULL DEFAULT '{}'::jsonb, task_id uuid, run_id uuid,
           created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(conversation_id,sequence),
           FOREIGN KEY(conversation_id,owner_id) REFERENCES assistant_lab.conversations(id,owner_id))""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.operations (
           id uuid PRIMARY KEY, task_id uuid NOT NULL, run_id uuid NOT NULL, owner_id text NOT NULL,
           tool text NOT NULL, arguments jsonb NOT NULL, state text NOT NULL DEFAULT 'started'
             CHECK(state IN ('started','completed','failed','unknown')),
           result jsonb, created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz,
           FOREIGN KEY(run_id,task_id,owner_id) REFERENCES assistant_lab.runs(id,task_id,owner_id))""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.model_usage (
           id uuid PRIMARY KEY, task_id uuid NOT NULL, run_id uuid NOT NULL, owner_id text NOT NULL,
           record jsonb NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
           FOREIGN KEY(run_id,task_id,owner_id) REFERENCES assistant_lab.runs(id,task_id,owner_id))""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.memories (
           id uuid PRIMARY KEY, owner_id text NOT NULL, body text NOT NULL, source text NOT NULL,
           embedding_model text NOT NULL, dimensions integer NOT NULL CHECK(dimensions BETWEEN 1 AND 4096),
           embedding public.vector NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
           CHECK(public.vector_dims(embedding)=dimensions))""",
    """CREATE INDEX IF NOT EXISTS memory_scope ON assistant_lab.memories(owner_id,embedding_model,dimensions)""",
)


class PostgresStore:
    def __init__(self, database_url: str):
        # Never include this value in repr, exceptions or telemetry.
        self._database_url = checked_text(database_url, "Адрес БД", 16_384)

    @contextmanager
    def connection(self) -> Iterator[Any]:
        try:
            import psycopg
            from psycopg.rows import dict_row
        except ImportError:
            raise StorageUnavailable("Нужен optional dependency postgres (psycopg 3).") from None
        try:
            with psycopg.connect(self._database_url, connect_timeout=5, row_factory=dict_row) as conn:
                yield conn
        except StorageError:
            raise
        except Exception:
            raise StorageUnavailable("Операция PostgreSQL не выполнена; проверьте доступность и схему БД.") from None

    def initialize_schema(self) -> None:
        with self.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(724816203)")
            row = conn.execute("SELECT EXISTS(SELECT 1 FROM pg_extension WHERE extname='vector') AS ready").fetchone()
            if not row["ready"]:
                raise StorageError("Администратор должен установить pgvector в БД приложения.")
            for statement in _DDL:
                conn.execute(statement)
            versions = conn.execute("SELECT version FROM assistant_lab.schema_version ORDER BY version").fetchall()
            if any(not 1 <= row["version"] <= SCHEMA_VERSION for row in versions):
                raise StorageError("Версия схемы не поддерживается этим приложением.")
            conn.execute("INSERT INTO assistant_lab.schema_version(version) VALUES(1) ON CONFLICT DO NOTHING")
            for statement in IDLE_DDL:
                conn.execute(statement)
            conn.execute("INSERT INTO assistant_lab.schema_version(version) VALUES(2) ON CONFLICT DO NOTHING")
            for statement in GROWTH_DDL:
                conn.execute(statement)
            conn.execute("INSERT INTO assistant_lab.schema_version(version) VALUES(%s) ON CONFLICT DO NOTHING",
                         (SCHEMA_VERSION,))

    def list_conversations(self, owner_id: str) -> list[dict]:
        with self.connection() as conn:
            return conn.execute("""
                SELECT c.id::text, c.title AS custom_title, coalesce(c.title,
                       nullif(split_part(replace(coalesce(first_message.content,first_task.goal),chr(13),chr(10)),chr(10),1),''),
                       c.id::text) AS title,
                       c.snapshot_id, c.snapshot_revision, latest.status, latest.error_code, CASE WHEN latest.status='queued' THEN left(latest.goal,120) END AS pending
                FROM assistant_lab.conversations c
                LEFT JOIN LATERAL (SELECT content FROM assistant_lab.messages WHERE conversation_id=c.id
                    AND role='user' ORDER BY sequence LIMIT 1) first_message ON true
                LEFT JOIN LATERAL (SELECT goal FROM assistant_lab.tasks WHERE conversation_id=c.id
                    ORDER BY created_at,id LIMIT 1) first_task ON true
                LEFT JOIN LATERAL (SELECT status, updated_at, error_code, goal FROM assistant_lab.tasks WHERE conversation_id=c.id
                    ORDER BY created_at DESC,id DESC LIMIT 1) latest ON true
                WHERE c.owner_id=%s ORDER BY coalesce(latest.updated_at,c.created_at) DESC,c.id
            """, (_owner(owner_id),)).fetchall()

    def rename_conversation(self, owner_id: str, conversation_id: str, title: str):
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        title = checked_text(title, "Название", 256)
        with self.connection() as conn:
            self._get_conversation(conn, owner_id, conversation_id, lock=True)
            conn.execute("UPDATE assistant_lab.conversations SET title=%s WHERE id=%s AND owner_id=%s",
                         (title, conversation_id, owner_id))

    def active_chat_tasks(self, owner_id: str, conversation_id: str) -> list[dict]:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        with self.connection() as conn:
            self._get_conversation(conn, owner_id, conversation_id)
            return conn.execute("""SELECT status, left(goal,80) AS goal, count(*) OVER() AS total
                FROM assistant_lab.tasks WHERE owner_id=%s AND conversation_id=%s AND status IN ('running','queued')
                ORDER BY (status='running') DESC,created_at,id LIMIT 3""",
                                (owner_id, conversation_id)).fetchall()

    def conversation_usage(self, owner_id: str, conversation_id: str):
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        with self.connection() as conn:
            self._get_conversation(conn, owner_id, conversation_id)
            return conn.execute("""SELECT coalesce(sum((u.record->>'total_tokens')::bigint),0) AS tokens,
                count(*) FILTER (WHERE u.record->>'total_tokens' IS NULL) AS unknown
                FROM assistant_lab.model_usage u JOIN assistant_lab.tasks t ON t.id=u.task_id
                WHERE t.owner_id=%s AND t.conversation_id=%s""", (owner_id, conversation_id)).fetchone()

    def messages_after(self, owner_id: str, conversation_id: str, cursor: int) -> list[dict]:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        if type(cursor) is not int or not 0 <= cursor <= 2**63 - 1:
            raise StorageError("Курсор истории должен быть неотрицательным целым числом.")
        with self.connection() as conn:
            self._get_conversation(conn, owner_id, conversation_id)
            return conn.execute("""SELECT sequence,role,content FROM assistant_lab.messages
                WHERE conversation_id=%s AND owner_id=%s AND sequence>%s
                ORDER BY sequence LIMIT 100""", (conversation_id, owner_id, cursor)).fetchall()

    def create_conversation(self, owner_id: str, title: str | None = None) -> Conversation:
        owner_id = _owner(owner_id)
        with self.connection() as conn:
            row = conn.execute("INSERT INTO assistant_lab.conversations(id,owner_id) VALUES(%s::uuid,%s) RETURNING *",
                               (str(uuid4()), owner_id)).fetchone()
            if title:
                conn.execute("UPDATE assistant_lab.conversations SET title=%s WHERE id=%s",
                             (checked_text(title, "Название", 256), row["id"]))
            return _conversation(row)

    @staticmethod
    def _get_conversation(conn: Any, owner_id: str, conversation_id: str, lock: bool = False) -> dict:
        sql = "SELECT * FROM assistant_lab.conversations WHERE id=%s::uuid AND owner_id=%s"
        row = conn.execute(sql + (" FOR UPDATE" if lock else ""), (conversation_id, owner_id)).fetchone()
        if row is None:
            raise StorageError("Разговор не найден или недоступен владельцу.")
        return row

    def get_conversation(self, owner_id: str, conversation_id: str) -> Conversation:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        with self.connection() as conn:
            return _conversation(self._get_conversation(conn, owner_id, conversation_id))

    @staticmethod
    def _append(conn: Any, owner_id: str, conversation_id: str, role: str, content: str | None,
                extra: dict, task_id: str | None = None, run_id: str | None = None) -> None:
        row = conn.execute("UPDATE assistant_lab.conversations SET next_sequence=next_sequence+1 "
                           "WHERE id=%s::uuid AND owner_id=%s RETURNING next_sequence",
                           (conversation_id, owner_id)).fetchone()
        if row is None:
            raise StorageError("Разговор не найден или недоступен владельцу.")
        conn.execute("INSERT INTO assistant_lab.messages(conversation_id,owner_id,sequence,role,content,extra,task_id,run_id) "
                     "VALUES(%s::uuid,%s,%s,%s,%s,%s::jsonb,%s::uuid,%s::uuid)",
                     (conversation_id, owner_id, row["next_sequence"], role, content,
                      _json(extra), task_id, run_id))

    def append_message(self, owner_id: str, conversation_id: str, role: str, content: str | None,
                       *, tool_calls: list | None = None, tool_call_id: str | None = None) -> None:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        if role not in {"user", "assistant", "tool"}:
            raise StorageError("Разрешены только роли user, assistant и tool.")
        if content is not None:
            checked_text(content, "Сообщение")
        if content is None and not (role == "assistant" and tool_calls):
            raise StorageError("У сообщения нет содержимого.")
        extra: dict = {}
        if tool_calls is not None:
            if role != "assistant" or not isinstance(tool_calls, list):
                raise StorageError("tool_calls разрешены только у assistant.")
            extra["tool_calls"] = tool_calls
        if tool_call_id is not None:
            if role != "tool":
                raise StorageError("tool_call_id разрешён только у tool.")
            extra["tool_call_id"] = checked_text(tool_call_id, "Tool call ID", 256)
        if role == "tool" and tool_call_id is None:
            raise StorageError("Результату инструмента нужен tool_call_id.")
        _json(extra)
        with self.connection() as conn:
            self._get_conversation(conn, owner_id, conversation_id, lock=True)
            self._append(conn, owner_id, conversation_id, role, content, extra)

    def history(self, owner_id: str, conversation_id: str) -> list[dict]:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        with self.connection() as conn:
            self._get_conversation(conn, owner_id, conversation_id)
            rows = conn.execute("SELECT role,content,extra FROM assistant_lab.messages "
                                "WHERE conversation_id=%s::uuid AND owner_id=%s ORDER BY sequence LIMIT 4097",
                                (conversation_id, owner_id)).fetchall()
        if len(rows) > 4096:
            raise StorageError("История превышает предел выдачи; требуется управление архивом контекста.")
        return [{"role": row["role"], "content": row["content"],
                 **{key: value for key, value in row["extra"].items() if key != "input_revision"}} for row in rows]

    def submit_task(self, owner_id: str, conversation_id: str, goal: str,
                    metadata: dict | None = None) -> Task:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        checked_text(goal, "Поручение", 32_768)
        if metadata is not None and not isinstance(metadata, dict):
            raise StorageError("Метаданные задачи должны быть объектом.")
        encoded = _json(metadata or {}, 32_768)
        with self.connection() as conn:
            return self.enqueue(conn, owner_id, conversation_id, goal, encoded)

    def bind_snapshot(self, owner, cid, sid):
        with self.connection() as conn:
            row = self._get_conversation(conn, owner, cid, lock=True)
            if row["snapshot_id"] != sid:
                conn.execute("""UPDATE assistant_lab.conversations SET snapshot_id=%s,
                    snapshot_revision=snapshot_revision+1 WHERE owner_id=%s AND id=%s""", (sid, owner, cid))

    def enqueue(self, conn, owner_id, conversation_id, goal, encoded):
        row = self._get_conversation(conn, owner_id, conversation_id, lock=True)
        metadata = json.loads(encoded)
        if "attachment_ids" in metadata or "snapshot_revision" in metadata and metadata.get("kind", "chat") == "chat":
            from .attachments import selected_rows
            if (not row["snapshot_id"] or metadata.get("kind", "chat") != "chat"
                    or metadata.get("snapshot_revision") != row["snapshot_revision"]):
                raise StorageError("Рабочая область изменилась. Проверьте снимок и отправьте поручение снова.")
            if "attachment_ids" in metadata:
                selected_rows(conn, owner_id, conversation_id, metadata["attachment_ids"])
        if row["snapshot_id"] and metadata.get("kind", "chat") == "chat":
            metadata.update(kind="sandbox", snapshot_id=row["snapshot_id"], snapshot_revision=row["snapshot_revision"])
            encoded = _json(metadata, 32768)
        # Coordinate publication with submissions, including Telegram's update transaction.
        conn.execute("SELECT pg_advisory_xact_lock_shared(%s, hashtext(%s))",
                     (_IDLE_LOCK_NAMESPACE, owner_id))
        row = conn.execute("INSERT INTO assistant_lab.tasks(id,owner_id,conversation_id,goal,status,metadata) "
                           "VALUES(%s::uuid,%s,%s::uuid,%s,'queued',%s::jsonb) RETURNING *",
                           (str(uuid4()), owner_id, conversation_id, checked_text(goal, "Поручение", 32768), encoded)).fetchone()
        return _task(row)

    @staticmethod
    def _has_active_tasks(conn, owner_id: str) -> bool:
        row = conn.execute("SELECT EXISTS(SELECT 1 FROM assistant_lab.tasks "
                           "WHERE owner_id=%s AND status IN ('queued','running')) AS active",
                           (owner_id,)).fetchone()
        return row["active"]

    def has_active_tasks(self, owner_id: str) -> bool:
        owner_id = _owner(owner_id)
        with self.connection() as conn:
            return self._has_active_tasks(conn, owner_id)

    @contextmanager
    def idle_publication(self, owner_id: str, *, state: IdleProjectState | None = None) -> Iterator[bool]:
        """Hold the enqueue gate across the final check and atomic rename."""
        owner_id = _owner(owner_id)
        connection = self.connection() if state is None else nullcontext(state.conn)
        with connection as conn, conn.transaction():
            # Read a fresh snapshot after acquiring the gate.
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            lock = conn.execute("SELECT pg_try_advisory_xact_lock(%s, hashtext(%s)) AS acquired",
                                (_IDLE_LOCK_NAMESPACE, owner_id)).fetchone()
            yield lock["acquired"] and not self._has_active_tasks(conn, owner_id)

    @contextmanager
    def idle_project(self, owner_id: str, project: str) -> Iterator[IdleProjectState | None]:
        owner_id = _owner(owner_id)
        project = checked_text(project, "project", 64)
        worker_error = None
        with self.connection() as conn:
            with conn.transaction():
                lock = conn.execute("SELECT pg_try_advisory_lock(%s, hashtext(%s)) AS acquired",
                                    (_IDLE_PROJECT_NAMESPACE, json.dumps([owner_id, project]))).fetchone()
            try:
                yield IdleProjectState(conn, owner_id, project) if lock["acquired"] else None
            except (ActivityBusy, ConfigError, ModelError, OSError, ValueError) as error:
                worker_error = error
        if worker_error is not None:
            raise worker_error

    def get_task(self, owner_id: str, task_id: str) -> Task:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        with self.connection() as conn:
            row = conn.execute("SELECT * FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s",
                               (task_id, owner_id)).fetchone()
            if row is None:
                raise StorageError("Задача не найдена или недоступна владельцу.")
            return _task(row)

    def list_tasks(self, owner_id: str, limit: int = 20) -> list[Task]:
        owner_id = _owner(owner_id)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise StorageError("Лимит задач должен быть от 1 до 100.")
        with self.connection() as conn:
            rows = conn.execute("SELECT * FROM assistant_lab.tasks WHERE owner_id=%s "
                                "ORDER BY created_at DESC,id DESC LIMIT %s", (owner_id, limit)).fetchall()
            return [_task(row) for row in rows]

    def claim_task(self, owner_id: str | None = None, *, lease_seconds: int = 30) -> Task | None:
        if owner_id is not None:
            _owner(owner_id)
        lease_seconds = _lease_seconds(lease_seconds)
        with self.connection() as conn:
            # Lock the conversation first: even two workers cannot concurrently
            # execute two tasks whose responses share the same history.
            sql = ("SELECT c.id,c.owner_id FROM assistant_lab.conversations c WHERE "
                   "EXISTS(SELECT 1 FROM assistant_lab.tasks q WHERE q.conversation_id=c.id AND q.status='queued') "
                   "AND NOT EXISTS(SELECT 1 FROM assistant_lab.tasks r WHERE r.conversation_id=c.id "
                   "AND r.status IN ('running','waiting_input','waiting_approval')) ")
            params: tuple = ()
            if owner_id is not None:
                sql += "AND c.owner_id=%s "
                params = (owner_id,)
            sql += ("ORDER BY (SELECT min(q.created_at) FROM assistant_lab.tasks q WHERE q.conversation_id=c.id "
                    "AND q.status='queued'),c.id FOR UPDATE OF c SKIP LOCKED LIMIT 1")
            conversation = conn.execute(sql, params).fetchone()
            if conversation is None:
                return None
            row = conn.execute("SELECT * FROM assistant_lab.tasks WHERE conversation_id=%s::uuid "
                               "AND status='queued' ORDER BY CASE WHEN jsonb_typeof(metadata->'turn_number')='number' "
                               "THEN (metadata->>'turn_number')::numeric END NULLS FIRST,created_at,id "
                               "FOR UPDATE SKIP LOCKED LIMIT 1",
                               (str(conversation["id"]),)).fetchone()
            if row is None:
                return None
            run_id = str(uuid4())
            conn.execute("INSERT INTO assistant_lab.runs(id,task_id,owner_id,status) VALUES(%s::uuid,%s::uuid,%s,'running')",
                         (run_id, str(row["id"]), row["owner_id"]))
            claimed = conn.execute("UPDATE assistant_lab.tasks SET status='running',run_id=%s::uuid,"
                                   "heartbeat_at=clock_timestamp(),lease_expires_at=clock_timestamp()+make_interval(secs=>%s),"
                                   "updated_at=clock_timestamp() WHERE id=%s::uuid RETURNING *",
                                   (run_id, lease_seconds, str(row["id"]))).fetchone()
            return _task(claimed)

    @staticmethod
    def _locked_task(conn: Any, owner_id: str, task_id: str) -> dict:
        """All control transitions lock conversation before task, like claim/finish."""
        current = conn.execute("SELECT conversation_id FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s",
                               (task_id, owner_id)).fetchone()
        if current is None:
            raise StorageError("Задача не найдена или недоступна владельцу.")
        PostgresStore._get_conversation(conn, owner_id, str(current["conversation_id"]), lock=True)
        row = conn.execute("SELECT * FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s FOR UPDATE",
                           (task_id, owner_id)).fetchone()
        if row is None:
            raise StorageError("Задача не найдена или недоступна владельцу.")
        return row

    @contextmanager
    def run_guard(self, owner_id: str, task_id: str, run_id: str) -> Iterator[RunGuard]:
        """A session lock proves a live executor still owns this attempt.

        An expired heartbeat alone cannot release a task while its executor
        holds this lock. The connection is dedicated and has no long transaction.
        """
        owner_id, task_id, run_id = _owner(owner_id), checked_id(task_id), checked_id(run_id)
        with self.connection() as conn:
            conn.autocommit = True
            conn.execute("SET statement_timeout='2s'")
            locked = conn.execute("SELECT pg_try_advisory_lock(hashtextextended(%s,%s)) AS locked",
                                  (run_id, _RUN_LOCK_SALT)).fetchone()["locked"]
            if not locked:
                yield RunGuard(conn, False)
                return
            try:
                row = conn.execute("SELECT 1 FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s "
                                   "AND run_id=%s::uuid AND status='running' "
                                   "AND lease_expires_at>clock_timestamp()", (task_id, owner_id, run_id)).fetchone()
                yield RunGuard(conn, row is not None)
            finally:
                # Closing a disconnected session releases its lock server-side;
                # raw driver details are suppressed by connection().
                if not conn.closed:
                    conn.execute("SELECT pg_advisory_unlock(hashtextextended(%s,%s))",
                                 (run_id, _RUN_LOCK_SALT))

    def heartbeat(self, owner_id: str, task_id: str, run_id: str, *, lease_seconds: int = 30) -> dict:
        owner_id, task_id, run_id = _owner(owner_id), checked_id(task_id), checked_id(run_id)
        lease_seconds = _lease_seconds(lease_seconds)
        with self.connection() as conn:
            row = conn.execute("UPDATE assistant_lab.tasks SET heartbeat_at=clock_timestamp(),"
                               "lease_expires_at=clock_timestamp()+make_interval(secs=>%s) "
                               "WHERE id=%s::uuid AND owner_id=%s AND run_id=%s::uuid AND status='running' "
                               "AND lease_expires_at>clock_timestamp() RETURNING cancel_requested_at",
                               (lease_seconds, task_id, owner_id, run_id)).fetchone()
            return {"active": row is not None,
                    "cancel_requested": row is not None and row["cancel_requested_at"] is not None}

    def request_cancel(self, owner_id: str, task_id: str) -> Task:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        with self.connection() as conn:
            row = self._locked_task(conn, owner_id, task_id)
            if row["status"] == "canceled":
                return _task(row)
            if row["status"] not in {"queued", "running", "waiting_input", "waiting_approval"}:
                raise StorageError("Завершённую задачу отменить нельзя.")
            status = "running" if row["status"] == "running" else "canceled"
            result = row["result"] if status == "running" else {"text": "Задача отменена владельцем."}
            updated = conn.execute("UPDATE assistant_lab.tasks SET status=%s,cancel_requested_at=coalesce("
                                   "cancel_requested_at,clock_timestamp()),updated_at=clock_timestamp(),result=%s::jsonb "
                                   "WHERE id=%s::uuid RETURNING *", (status, _json(result), task_id)).fetchone()
            return _task(updated)

    def recover_expired(self, owner_id: str | None = None, *, limit: int = 20,
                        include_legacy: bool = False) -> list[Task]:
        """End lost attempts without requeueing or repeating any effects.

        Legacy running rows have no lease and are excluded unless the operator
        explicitly confirms that old workers have been stopped.
        """
        if owner_id is not None:
            owner_id = _owner(owner_id)
        if type(limit) is not int or not 1 <= limit <= 100 or type(include_legacy) is not bool:
            raise StorageError("Некорректные параметры восстановления очереди.")
        recovered = []
        expired = "(t.lease_expires_at<clock_timestamp()" + (" OR t.lease_expires_at IS NULL" if include_legacy else "") + ")"
        with self.connection() as conn:
            query = ("SELECT c.id,c.owner_id FROM assistant_lab.conversations c WHERE EXISTS("
                     "SELECT 1 FROM assistant_lab.tasks t WHERE t.conversation_id=c.id AND t.status='running' AND "
                     + expired + ") ")
            params: tuple = ()
            if owner_id is not None:
                query += "AND c.owner_id=%s "
                params = (owner_id,)
            rows = conn.execute(query + "ORDER BY c.id FOR UPDATE OF c SKIP LOCKED LIMIT %s",
                                (*params, limit)).fetchall()
            for conversation in rows:
                attempts = conn.execute("SELECT * FROM assistant_lab.tasks t WHERE t.conversation_id=%s::uuid "
                                        "AND t.status='running' AND " + expired + " FOR UPDATE OF t SKIP LOCKED",
                                        (str(conversation["id"]),)).fetchall()
                for task in attempts:
                    run_id = str(task["run_id"])
                    locked = conn.execute("SELECT pg_try_advisory_xact_lock(hashtextextended(%s,%s)) AS locked",
                                          (run_id, _RUN_LOCK_SALT)).fetchone()["locked"]
                    if not locked:
                        continue
                    conn.execute("UPDATE assistant_lab.operations SET state='unknown',finished_at=clock_timestamp() "
                                 "WHERE task_id=%s::uuid AND run_id=%s::uuid AND state='started'",
                                 (str(task["id"]), run_id))
                    review = conn.execute("SELECT EXISTS(SELECT 1 FROM assistant_lab.operations WHERE task_id=%s::uuid "
                                          "AND run_id=%s::uuid AND state='unknown') AS required",
                                          (str(task["id"]), run_id)).fetchone()["required"]
                    # A lost sandbox executor may leave its snapshot lease and
                    # an orphan container; only the owner may reconcile/unlock.
                    review = review or task["metadata"].get("kind") == "sandbox"
                    result = {"text": "Исполнитель потерян. Попытка прервана; действия автоматически не повторяются.",
                              "requires_review": review}
                    updated = conn.execute("UPDATE assistant_lab.tasks SET status='interrupted',error_code='worker_lost',"
                                           "result=%s::jsonb,updated_at=clock_timestamp() WHERE id=%s::uuid RETURNING *",
                                           (_json(result), str(task["id"]))).fetchone()
                    conn.execute("UPDATE assistant_lab.runs SET status='interrupted',error_code='worker_lost',"
                                 "finished_at=clock_timestamp() WHERE id=%s::uuid", (run_id,))
                    recovered.append(_task(updated))
        return recovered

    def resume_task(self, owner_id: str, task_id: str, answer: str) -> Task:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        answer = checked_text(answer, "Ответ на уточнение", 16_384)
        with self.connection() as conn:
            row = self._locked_task(conn, owner_id, task_id)
            if row["status"] != "waiting_input":
                raise StorageError("Ответить можно только задаче в состоянии waiting_input.")
            revision = row["input_revision"] + 1
            if revision > 8:
                raise StorageError("Превышен предел восьми уточнений одной задачи.")
            question = (row["result"] or {}).get("question") or (row["result"] or {}).get("text")
            if not isinstance(question, str) or not question.strip():
                latest = conn.execute("SELECT content FROM assistant_lab.messages WHERE task_id=%s::uuid AND owner_id=%s "
                                      "AND role='assistant' ORDER BY sequence DESC LIMIT 1", (task_id, owner_id)).fetchone()
                question = latest["content"] if latest else "Уточнение поручения"
            question = checked_text(question, "Уточнение", 16_384)
            sizes = conn.execute("SELECT coalesce(sum(octet_length(question)+octet_length(answer)),0) AS size, "
                                 "coalesce(sum(octet_length(answer)),0) AS answers "
                                 "FROM assistant_lab.task_inputs WHERE task_id=%s::uuid AND owner_id=%s",
                                 (task_id, owner_id)).fetchone()
            if sizes["answers"] + len(answer.encode("utf-8")) > 16_384:
                raise StorageError("Суммарные ответы на уточнения превышают 16 КиБ.")
            if sizes["size"] + len(question.encode("utf-8")) + len(answer.encode("utf-8")) > 32_768:
                raise StorageError("Суммарный текст уточнений превышает 32 КиБ.")
            conn.execute("INSERT INTO assistant_lab.task_inputs(task_id,owner_id,revision,question,answer) "
                         "VALUES(%s::uuid,%s,%s,%s,%s)", (task_id, owner_id, revision, question, answer))
            updated = conn.execute("UPDATE assistant_lab.tasks SET status='queued',run_id=NULL,result=NULL,error_code=NULL,"
                                   "input_revision=%s,input_text=%s,heartbeat_at=NULL,lease_expires_at=NULL,"
                                   "cancel_requested_at=NULL,updated_at=clock_timestamp() WHERE id=%s::uuid RETURNING *",
                                   (revision, answer, task_id)).fetchone()
            return _task(updated)

    def task_inputs(self, owner_id: str, task_id: str) -> list[dict]:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        with self.connection() as conn:
            row = conn.execute("SELECT id FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s",
                               (task_id, owner_id)).fetchone()
            if row is None:
                raise StorageError("Задача не найдена или недоступна владельцу.")
            return conn.execute("SELECT revision,question,answer FROM assistant_lab.task_inputs WHERE task_id=%s::uuid "
                                "AND owner_id=%s ORDER BY revision", (task_id, owner_id)).fetchall()

    def prepare_attempt(self, owner_id: str, task_id: str, run_id: str) -> tuple[list[dict], str]:
        """Persist this input once and return history preceding that exact turn."""
        owner_id, task_id, run_id = _owner(owner_id), checked_id(task_id), checked_id(run_id)
        with self.connection() as conn:
            task = self._locked_task(conn, owner_id, task_id)
            if task["status"] != "running" or str(task["run_id"]) != run_id:
                raise StorageError("Попытка задачи больше не активна.")
            content = task["input_text"] if task["input_revision"] else task["goal"]
            content = checked_text(content, "Вход задачи", 32_768)
            existing = conn.execute("SELECT sequence FROM assistant_lab.messages WHERE task_id=%s::uuid AND owner_id=%s "
                                    "AND role='user' AND extra->>'input_revision'=%s ORDER BY sequence LIMIT 1",
                                    (task_id, owner_id, str(task["input_revision"]))).fetchone()
            if existing is None:
                self._append(conn, owner_id, str(task["conversation_id"]), "user", content,
                             {"input_revision": task["input_revision"]}, task_id, run_id)
                existing = conn.execute("SELECT next_sequence AS sequence FROM assistant_lab.conversations WHERE id=%s::uuid",
                                        (str(task["conversation_id"]),)).fetchone()
            rows = conn.execute("SELECT role,content,extra FROM assistant_lab.messages WHERE conversation_id=%s::uuid "
                                "AND owner_id=%s AND sequence<%s ORDER BY sequence LIMIT 4097",
                                (str(task["conversation_id"]), owner_id, existing["sequence"])).fetchall()
            if len(rows) > 4096:
                raise StorageError("История превышает предел выдачи; требуется управление архивом контекста.")
            history = [{"role": row["role"], "content": row["content"],
                        **{key: value for key, value in row["extra"].items() if key != "input_revision"}} for row in rows]
            return history, content

    def finish_task(self, owner_id: str, task_id: str, status: str, result: dict | None = None,
                    error_code: str | None = None, *, expected_run_id: str | None = None,
                    assistant_text: str | None = None) -> Task:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        if status not in _FINAL_STATES or (result is not None and not isinstance(result, dict)):
            raise StorageError("Недопустимый результат или конечное состояние задачи.")
        encoded = None if result is None else _json(result)
        if error_code is not None:
            checked_text(error_code, "Код ошибки", 128)
        if assistant_text is not None:
            checked_text(assistant_text, "Ответ")
        if expected_run_id is not None:
            expected_run_id = checked_id(expected_run_id)
        with self.connection() as conn:
            current = conn.execute("SELECT conversation_id FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s",
                                   (task_id, owner_id)).fetchone()
            if current is None:
                raise StorageError("Задача не найдена или недоступна владельцу.")
            conversation_id = str(current["conversation_id"])
            self._get_conversation(conn, owner_id, conversation_id, lock=True)
            row = conn.execute("SELECT * FROM assistant_lab.tasks WHERE id=%s::uuid AND owner_id=%s FOR UPDATE",
                               (task_id, owner_id)).fetchone()
            if row["status"] != "running" or (expected_run_id is not None and str(row["run_id"]) != expected_run_id):
                raise StorageError("Задача уже завершена или запущена другой попыткой.")
            if row["cancel_requested_at"] is not None:
                status, error_code = "canceled", "owner_canceled"
                result = {"text": "Задача отменена владельцем. Выполненные действия не откатываются автоматически."}
                assistant_text = result["text"]
            elif status not in {"canceled", "interrupted"} and row["lease_expires_at"] is not None:
                active = conn.execute("SELECT %s>clock_timestamp() AS active", (row["lease_expires_at"],)).fetchone()["active"]
                if not active:
                    status, error_code = "interrupted", "worker_lease_lost"
                    result = {"text": "Lease исполнителя истекла. Попытка прервана без автоматического повтора."}
                    assistant_text = result["text"]
            if status in {"canceled", "interrupted"}:
                conn.execute("UPDATE assistant_lab.operations SET state='unknown',finished_at=clock_timestamp() "
                             "WHERE task_id=%s::uuid AND run_id=%s::uuid AND state='started'",
                             (task_id, str(row["run_id"])))
                review = conn.execute("SELECT EXISTS(SELECT 1 FROM assistant_lab.operations WHERE task_id=%s::uuid "
                                      "AND run_id=%s::uuid AND state='unknown') AS required",
                                      (task_id, str(row["run_id"]))).fetchone()["required"]
                result = {**(result or {}), "requires_review": review}
            encoded = None if result is None else _json(result)
            updated = conn.execute("UPDATE assistant_lab.tasks SET status=%s,result=%s::jsonb,error_code=%s,updated_at=now() "
                                   "WHERE id=%s::uuid RETURNING *", (status, encoded, error_code, task_id)).fetchone()
            conn.execute("UPDATE assistant_lab.runs SET status=%s,error_code=%s,finished_at=now() WHERE id=%s::uuid",
                         (status, error_code, str(row["run_id"])))
            if assistant_text is not None:
                self._append(conn, owner_id, conversation_id, "assistant", assistant_text, {}, task_id, str(row["run_id"]))
            return _task(updated)

    def begin_operation(self, owner_id: str, task_id: str, run_id: str, tool: str,
                        arguments: dict) -> str:
        owner_id, task_id, run_id = _owner(owner_id), checked_id(task_id), checked_id(run_id)
        checked_text(tool, "Инструмент", 256)
        if not isinstance(arguments, dict):
            raise StorageError("Аргументы операции должны быть объектом.")
        encoded, operation_id = _json(arguments), str(uuid4())
        with self.connection() as conn:
            # Locking the current attempt serializes intent against cancel and
            # recovery. A superseded or expired executor cannot start an effect.
            task = self._locked_task(conn, owner_id, task_id)
            if (task["status"] != "running" or str(task["run_id"]) != run_id
                    or task["cancel_requested_at"] is not None):
                raise StorageError("Попытка задачи больше не допускает новые операции.")
            if task["lease_expires_at"] is not None:
                active = conn.execute("SELECT %s>clock_timestamp() AS active", (task["lease_expires_at"],)).fetchone()["active"]
                if not active:
                    raise StorageError("Lease исполнителя истекла.")
            conn.execute("INSERT INTO assistant_lab.operations(id,task_id,run_id,owner_id,tool,arguments) "
                         "VALUES(%s::uuid,%s::uuid,%s::uuid,%s,%s,%s::jsonb)",
                         (operation_id, task_id, run_id, owner_id, tool, encoded))
        return operation_id

    def finish_operation(self, owner_id: str, operation_id: str, state: str, result: dict) -> None:
        owner_id, operation_id = _owner(owner_id), checked_id(operation_id)
        if state not in {"completed", "failed", "unknown"} or not isinstance(result, dict):
            raise StorageError("Некорректный результат операции.")
        encoded = _json(result, 524_288)
        with self.connection() as conn:
            row = conn.execute("UPDATE assistant_lab.operations SET state=%s,result=%s::jsonb,finished_at=now() "
                               "WHERE id=%s::uuid AND owner_id=%s AND state='started' RETURNING id",
                               (state, encoded, operation_id, owner_id)).fetchone()
            if row is None:
                raise StorageError("Операция не найдена, недоступна или уже завершена.")

    def record_usage(self, owner_id: str, task_id: str, run_id: str, record: dict) -> None:
        owner_id, task_id, run_id = _owner(owner_id), checked_id(task_id), checked_id(run_id)
        if not isinstance(record, dict):
            raise StorageError("Usage должен быть объектом.")
        approved = {key: value for key, value in record.items() if key in _USAGE_FIELDS}
        for key, value in approved.items():
            if value is None:
                continue
            if key in {"model", "request_id", "status", "purpose"}:
                checked_text(value, "Метаданные вызова", 512)
            elif key == "usage_known":
                if type(value) is not bool:
                    raise StorageError("usage_known должен быть boolean или null.")
            elif key == "duration_ms":
                try:
                    valid_duration = (not isinstance(value, bool) and isinstance(value, (int, float))
                                      and math.isfinite(value) and value >= 0)
                except OverflowError:
                    valid_duration = False
                if not valid_duration:
                    raise StorageError("Некорректная длительность вызова.")
            elif type(value) is not int or value < 0:
                raise StorageError("Usage должен содержать неотрицательные целые токены или null.")
        encoded = _json(approved, 8192)
        with self.connection() as conn:
            conn.execute("INSERT INTO assistant_lab.model_usage(id,task_id,run_id,owner_id,record) "
                         "VALUES(%s::uuid,%s::uuid,%s::uuid,%s,%s::jsonb)",
                         (str(uuid4()), task_id, run_id, owner_id, encoded))

    def usage(self, owner_id: str, task_id: str) -> list[dict]:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        with self.connection() as conn:
            rows = conn.execute("SELECT run_id,record FROM assistant_lab.model_usage WHERE owner_id=%s "
                                "AND task_id=%s::uuid ORDER BY created_at,id", (owner_id, task_id)).fetchall()
        return [{"run_id": str(row["run_id"]), **row["record"]} for row in rows]

    def cancel_queued(self, owner_id: str, task_id: str) -> Task:
        owner_id, task_id = _owner(owner_id), checked_id(task_id)
        with self.connection() as conn:
            row = conn.execute("UPDATE assistant_lab.tasks SET status='canceled',updated_at=now() "
                               "WHERE id=%s::uuid AND owner_id=%s AND status='queued' RETURNING *",
                               (task_id, owner_id)).fetchone()
            if row is None:
                raise StorageError("Отменить можно только свою задачу в состоянии queued.")
            return _task(row)

    def idle_results(self, owner_id: str, project: str | None = None) -> list[dict]:
        """Return the current completed attempt for each selected background task."""
        owner_id = _owner(owner_id)
        if project is not None:
            project = checked_text(project, "project", 64)
        with self.connection() as conn:
            return conn.execute("""
                SELECT t.project,t.target,t.goal,a.attempt,a.run_id,a.base_commit,
                       a.updated_at,a.artifacts
                FROM assistant_lab.idle_tasks t JOIN assistant_lab.idle_attempts a
                    ON a.task_id=t.id AND a.attempt=t.current_attempt
                WHERE t.owner_id=%s AND a.status='completed'
                    AND (%s::text IS NULL OR t.project=%s)
                ORDER BY t.project,a.updated_at DESC,t.target,t.id
                """, (owner_id, project, project)).fetchall()

    def dashboard(self, owner_id: str, limit: int = 100) -> list[dict]:
        owner_id = _owner(owner_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise StorageError("Для дашборда допустимо от 1 до 1000 задач.")
        with self.connection() as conn:
            rows = conn.execute("""WITH recent AS (
                SELECT id,status,created_at,'owner' AS kind,NULL::text AS project,NULL::text AS goal,
                       NULL::integer AS attempt,NULL::text AS reason
                FROM assistant_lab.tasks WHERE owner_id=%s
                UNION ALL
                SELECT t.id,coalesce(a.status,'queued'),t.created_at,'idle',t.project,t.goal,a.attempt,a.reason
                FROM assistant_lab.idle_tasks t LEFT JOIN assistant_lab.idle_attempts a
                    ON a.task_id=t.id AND a.attempt=t.current_attempt
                WHERE t.owner_id=%s AND (a.status IS NOT NULL OR t.current_attempt=0 AND t.growth IS NOT NULL)
                ORDER BY created_at DESC,id LIMIT %s)
                SELECT t.*, usage.requests,usage.unknown_requests,usage.measured_tokens,
                       usage.unknown_reserve,usage.duration_ms, history.attempts
                FROM recent t
                LEFT JOIN LATERAL (
                    SELECT count(u.id) AS requests,
                      count(u.id) FILTER(WHERE u.record->>'total_tokens' IS NULL) AS unknown_requests,
                      coalesce(sum((u.record->>'total_tokens')::bigint),0) AS measured_tokens,
                      coalesce(sum((u.record->>'reserved_tokens')::bigint)
                        FILTER(WHERE u.record->>'total_tokens' IS NULL),0) AS unknown_reserve,
                      coalesce(sum((u.record->>'duration_ms')::numeric),0) AS duration_ms
                    FROM assistant_lab.model_usage u WHERE u.task_id=t.id AND u.owner_id=%s
                ) usage ON t.kind='owner'
                LEFT JOIN LATERAL (
                    SELECT jsonb_agg(jsonb_build_object('attempt',a.attempt,'status',a.status,'reason',a.reason,
                       'run_id',a.run_id,'base_commit',a.base_commit,'transitions',a.transitions)
                       ORDER BY a.attempt DESC) AS attempts
                    FROM assistant_lab.idle_attempts a WHERE a.task_id=t.id
                ) history ON t.kind='idle'
                ORDER BY t.created_at DESC,t.id""",
                                (owner_id, owner_id, limit, owner_id)).fetchall()
            return [{**row, "id": str(row["id"])} for row in rows]
