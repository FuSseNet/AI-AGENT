"""PostgreSQL persistence for the application; psycopg is an optional dependency.

No SQLite or in-memory fallback: a missing driver/database is an explicit error.
The infrastructure administrator installs pgvector; the application owns only
its assistant_lab schema and its own migrations.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import json
import math
from typing import Any, Iterator
from uuid import UUID, uuid4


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


_STATES = frozenset({"queued", "running", "waiting_input", "waiting_approval",
                     "completed", "failed", "canceled", "interrupted"})
_FINAL_STATES = _STATES - {"queued", "running"}
_USAGE_FIELDS = frozenset({"model", "request_id", "status", "duration_ms",
                           "input_tokens", "output_tokens", "total_tokens", "purpose",
                           "reserved_tokens", "usage_known"})
_MAX_TEXT = 65_536
_IDLE_LOCK_NAMESPACE = 724816204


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
                row["created_at"], row["updated_at"])


_DDL = (
    "CREATE SCHEMA IF NOT EXISTS assistant_lab",
    """CREATE TABLE IF NOT EXISTS assistant_lab.schema_version (
           version integer PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS assistant_lab.conversations (
           id uuid PRIMARY KEY, owner_id text NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
           next_sequence bigint NOT NULL DEFAULT 0, UNIQUE(id, owner_id))""",
    "ALTER TABLE assistant_lab.conversations ADD COLUMN IF NOT EXISTS title text",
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
            if any(row["version"] != 1 for row in versions):
                raise StorageError("Версия схемы не поддерживается этим приложением.")
            conn.execute("INSERT INTO assistant_lab.schema_version(version) VALUES(1) ON CONFLICT DO NOTHING")

    def list_conversations(self, owner_id: str) -> list[dict]:
        with self.connection() as conn:
            return conn.execute("""
                SELECT c.id::text, c.title AS custom_title, coalesce(c.title,
                       nullif(split_part(replace(coalesce(first_message.content,first_task.goal),chr(13),chr(10)),chr(10),1),''),
                       c.id::text) AS title,
                       latest.status, latest.error_code, CASE WHEN latest.status='queued' THEN left(latest.goal,120) END AS pending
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
        return [{"role": row["role"], "content": row["content"], **row["extra"]} for row in rows]

    def submit_task(self, owner_id: str, conversation_id: str, goal: str,
                    metadata: dict | None = None) -> Task:
        owner_id, conversation_id = _owner(owner_id), checked_id(conversation_id)
        checked_text(goal, "Поручение", 32_768)
        if metadata is not None and not isinstance(metadata, dict):
            raise StorageError("Метаданные задачи должны быть объектом.")
        encoded = _json(metadata or {}, 32_768)
        with self.connection() as conn:
            return self.enqueue(conn, owner_id, conversation_id, goal, encoded)

    def enqueue(self, conn, owner_id, conversation_id, goal, encoded):
        self._get_conversation(conn, owner_id, conversation_id, lock=True)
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
    def idle_publication(self, owner_id: str) -> Iterator[bool]:
        """Hold the enqueue gate across the final check and atomic rename."""
        owner_id = _owner(owner_id)
        with self.connection() as conn:
            # Read a fresh snapshot after acquiring the gate.
            conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
            lock = conn.execute("SELECT pg_try_advisory_xact_lock(%s, hashtext(%s)) AS acquired",
                                (_IDLE_LOCK_NAMESPACE, owner_id)).fetchone()
            yield lock["acquired"] and not self._has_active_tasks(conn, owner_id)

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

    def claim_task(self, owner_id: str | None = None) -> Task | None:
        if owner_id is not None:
            _owner(owner_id)
        with self.connection() as conn:
            # Lock the conversation first: even two workers cannot concurrently
            # execute two tasks whose responses share the same history.
            sql = ("SELECT c.id,c.owner_id FROM assistant_lab.conversations c WHERE "
                   "EXISTS(SELECT 1 FROM assistant_lab.tasks q WHERE q.conversation_id=c.id AND q.status='queued') "
                   "AND NOT EXISTS(SELECT 1 FROM assistant_lab.tasks r WHERE r.conversation_id=c.id AND r.status='running') ")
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
            claimed = conn.execute("UPDATE assistant_lab.tasks SET status='running',run_id=%s::uuid,updated_at=now() "
                                   "WHERE id=%s::uuid RETURNING *", (run_id, str(row["id"]))).fetchone()
            return _task(claimed)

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

    def dashboard(self, owner_id: str, limit: int = 100) -> list[dict]:
        owner_id = _owner(owner_id)
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise StorageError("Для дашборда допустимо от 1 до 1000 задач.")
        with self.connection() as conn:
            rows = conn.execute("""WITH recent AS (
                SELECT id,status,created_at FROM assistant_lab.tasks WHERE owner_id=%s
                ORDER BY created_at DESC,id LIMIT %s)
                SELECT t.id,t.status,t.created_at,count(u.id) AS requests,
                  count(u.id) FILTER(WHERE u.record->>'total_tokens' IS NULL) AS unknown_requests,
                  coalesce(sum((u.record->>'total_tokens')::bigint),0) AS measured_tokens,
                  coalesce(sum((u.record->>'reserved_tokens')::bigint)
                    FILTER(WHERE u.record->>'total_tokens' IS NULL),0) AS unknown_reserve,
                  coalesce(sum((u.record->>'duration_ms')::numeric),0) AS duration_ms
                FROM recent t LEFT JOIN assistant_lab.model_usage u ON u.task_id=t.id AND u.owner_id=%s
                GROUP BY t.id,t.status,t.created_at ORDER BY t.created_at DESC,t.id""",
                                (owner_id, limit, owner_id)).fetchall()
            return [{**row, "id": str(row["id"])} for row in rows]
