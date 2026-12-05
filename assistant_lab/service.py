"""One backend for channels: durable conversations and a transactional task queue.

tick is an explicit single-worker operation, not a background daemon. Process
crashes leave a visible running attempt for operator reconciliation; uncertain
external effects are never retried automatically.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
from contextlib import contextmanager, nullcontext
from threading import Event, Thread

from .storage import Conversation, PostgresStore, StorageError, Task, _json, checked_text
from .telemetry import span
from .task_control import ExecutionControl, TaskStopped, checkpoint


@dataclass(frozen=True)
class ExecutionOutcome:
    status: str
    text: str
    error_code: str | None = None
    result: dict | None = None


class AssistantService:
    def __init__(self, store: PostgresStore, *, tracing=None,
                 lease_seconds: int = 30, heartbeat_seconds: float = 5):
        if (type(lease_seconds) is not int or not 2 <= lease_seconds <= 3600
                or isinstance(heartbeat_seconds, bool) or not isinstance(heartbeat_seconds, (int, float))
                or not 0 < heartbeat_seconds <= lease_seconds / 3):
            raise StorageError("Heartbeat должен быть положительным и не больше трети lease.")
        self.store = store
        self.tracing = tracing
        self.lease_seconds, self.heartbeat_seconds = lease_seconds, heartbeat_seconds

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

    def cancel(self, owner_id: str, task_id: str) -> Task:
        return self.store.request_cancel(owner_id, task_id)

    def answer(self, owner_id: str, task_id: str, text: str) -> Task:
        """Reply to an explicit waiting_input task; permissions remain unchanged."""
        return self.store.resume_task(owner_id, task_id, text)

    def recover(self, owner_id: str | None = None, *, executor=None,
                include_legacy: bool = False) -> list[Task]:
        recovered = self.store.recover_expired(owner_id, include_legacy=include_legacy)
        if executor is not None and callable(getattr(executor, "recover", None)):
            for task in recovered:
                executor.recover(task)
        return recovered

    @contextmanager
    def _watch(self, task: Task, guard):
        def check():
            guard.check()
            return self.store.heartbeat(task.owner_id, task.id, task.run_id,
                                        lease_seconds=self.lease_seconds)

        control = ExecutionControl(checker=check, run_id=task.run_id, task_id=task.id)
        stopped = Event()

        def heartbeat():
            while not stopped.wait(self.heartbeat_seconds):
                try:
                    control.checkpoint()
                except TaskStopped:
                    return

        worker = Thread(target=heartbeat, daemon=True, name="assistant-task-heartbeat")
        with control.activate():
            worker.start()
            try:
                yield control
            finally:
                stopped.set()
                worker.join(timeout=3)

    def tick(self, executor: Callable[[Task, list[dict]], str | ExecutionOutcome],
             owner_id: str | None = None) -> Task | None:
        self.recover(owner_id, executor=executor)
        task = self.store.claim_task(owner_id, lease_seconds=self.lease_seconds)
        if task is None:
            return None
        with self.store.run_guard(task.owner_id, task.id, task.run_id) as guard:
            if not guard:
                raise StorageError("Попытка уже исполняется или потеряла право выполнения.")
            with self._watch(task, guard), self.tracing.activate() if self.tracing else nullcontext():
                with span("task.lifecycle", attributes={"task_id": task.id, "run_id": task.run_id}) as trace:
                    result = self._perform(task, executor)
                    trace.set(status=result.status)
                    trace.set_status("completed" if result.status == "completed" else "failed")
                    return result

    def _perform(self, task: Task, executor) -> Task:
        try:
            # The executor adds the new user goal to its own model context.
            # Persist it here, but supply only the preceding dialog to avoid a
            # duplicate and to keep still-queued goals out of the conversation.
            checkpoint()
            history, current_input = self.store.prepare_attempt(task.owner_id, task.id, task.run_id)
            output = executor(task, history)
            checkpoint()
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
        except TaskStopped as stopped:
            status = "canceled" if stopped.reason == "canceled" else "interrupted"
            text = ("Поручение отменено. Уже выполненные действия не откатываются автоматически."
                    if status == "canceled" else
                    "Попытка остановлена после потери связи или права выполнения. Проверьте журнал операций.")
            return self.store.finish_task(task.owner_id, task.id, status, {"text": text},
                                          "cancel_requested" if status == "canceled" else "worker_lease_lost",
                                          expected_run_id=task.run_id, assistant_text=text)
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
