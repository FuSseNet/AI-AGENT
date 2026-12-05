"""One backend for channels: durable conversations and a transactional task queue.

tick is an explicit single-worker operation, not a background daemon. Process
crashes leave a visible running attempt for operator reconciliation; uncertain
external effects are never retried automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
from contextlib import nullcontext

from .storage import Conversation, PostgresStore, StorageError, Task, _json, checked_text
from .telemetry import span


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str
    text: str
    error_code: str | None = None
    result: dict | None = None


class AssistantService:
    def __init__(self, store: PostgresStore, *, tracing=None):
        self.store = store
        self.tracing = tracing

    def bind_snapshot(self, owner, cid, sid, manager):
        if sid is not None:
            manager.load(sid)
        self.store.bind_snapshot(owner, cid, sid)

    def new_conversation(self, owner_id: str, title: str | None = None) -> Conversation:
        if title:
            return self.store.create_conversation(owner_id, title)
        return self.store.create_conversation(owner_id)

    def list_conversations(self, owner_id: str) -> list[dict]:
        return self.store.list_conversations(owner_id)

    def active_chat_tasks(self, owner_id: str, conversation_id: str):
        return self.store.active_chat_tasks(owner_id, conversation_id)

    def rename_conversation(self, owner_id: str, conversation_id: str, title: str):
        self.store.rename_conversation(owner_id, conversation_id, title)

    def conversation_usage(self, owner_id: str, conversation_id: str):
        return self.store.conversation_usage(owner_id, conversation_id)

    def messages_after(self, owner_id: str, conversation_id: str, cursor: int) -> list[dict]:
        return self.store.messages_after(owner_id, conversation_id, cursor)

    def resume_conversation(self, owner_id: str, conversation_id: str) -> Conversation:
        return self.store.get_conversation(owner_id, conversation_id)

    def history(self, owner_id: str, conversation_id: str) -> list[dict]:
        return self.store.history(owner_id, conversation_id)

    def submit(self, owner_id: str, conversation_id: str, goal: str,
               metadata: dict | None = None) -> Task:
        return self.store.submit_task(owner_id, conversation_id, goal, metadata)

    def list_tasks(self, owner_id: str, limit: int = 20) -> list[Task]:
        return self.store.list_tasks(owner_id, limit)

    def tick(self, executor: Callable[[Task, list[dict]], str | ExecutionOutcome],
             owner_id: str | None = None) -> Task | None:
        task = self.store.claim_task(owner_id)
        if task is None:
            return None
        with self.tracing.activate() if self.tracing else nullcontext():
            with span("task.lifecycle", attributes={"task_id": task.id, "run_id": task.run_id}) as trace:
                result = self._perform(task, executor)
                trace.set(status=result.status)
                trace.set_status("failed" if result.status == "failed" else "completed")
                return result

    def _perform(self, task: Task, executor) -> Task:
        try:
            # The executor adds the new user goal to its own model context.
            # Persist it here, but supply only the preceding dialog to avoid a
            # duplicate and to keep still-queued goals out of the conversation.
            history = self.store.history(task.owner_id, task.conversation_id)
            self.store.append_message(task.owner_id, task.conversation_id, "user", task.goal)
            output = executor(task, history)
            if isinstance(output, str):
                output = ExecutionOutcome("completed", output)
            if not isinstance(output, ExecutionOutcome) or output.status not in {
                "completed", "failed", "waiting_input", "waiting_approval", "canceled", "interrupted"
            }:
                raise StorageError("Исполнитель вернул недопустимый результат.")
            checked_text(output.text, "Ответ исполнителя")
            if output.result is not None:
                if not isinstance(output.result, dict):
                    raise StorageError("Результат исполнителя должен быть JSON-объектом.")
                _json(output.result)
            if output.error_code is not None:
                checked_text(output.error_code, "Код ошибки", 128)
        except KeyboardInterrupt:
            self.store.finish_task(task.owner_id, task.id, "interrupted", error_code="worker_interrupted",
                                   expected_run_id=task.run_id)
            raise
        except Exception:
            # No exception repr or message: provider errors can contain keys,
            # connection strings, user data or external API response bodies.
            return self.store.finish_task(task.owner_id, task.id, "failed", error_code="execution_failed",
                                          expected_run_id=task.run_id)
        result = output.result if output.result is not None else {"text": output.text}
        return self.store.finish_task(task.owner_id, task.id, output.status, result,
                                      output.error_code, expected_run_id=task.run_id,
                                      assistant_text=output.text)
