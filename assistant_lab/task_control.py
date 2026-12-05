"""Cooperative, attempt-scoped cancellation and fencing checkpoints.

Control is owned by the worker, never by model arguments.  It deliberately
raises outside Exception so model/tool adapters cannot retry a stopped attempt.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import threading


class TaskStopped(BaseException):
    def __init__(self, reason: str):
        if reason not in {"canceled", "lease_lost"}:
            raise ValueError("Неизвестная причина остановки задачи.")
        self.reason = reason
        super().__init__("Задача отменена." if reason == "canceled" else "Попытка потеряла право выполнения.")


_CURRENT: ContextVar[ExecutionControl | None] = ContextVar("assistant_execution_control", default=None)


class ExecutionControl:
    def __init__(self, checker=None, *, run_id=None, task_id=None, cancel_event=None):
        if checker is not None and not callable(checker):
            raise ValueError("Проверка состояния должна быть вызываемой.")
        self.checker, self.run_id, self.task_id = checker, run_id, task_id
        self.cancel_event = cancel_event if cancel_event is not None else threading.Event()
        self._reason = None
        self._state_lock = threading.Lock()
        self._poll_lock = threading.Lock()
        self._polling = threading.local()

    @property
    def reason(self):
        with self._state_lock:
            return self._reason

    def stop(self, reason: str = "canceled") -> None:
        if reason not in {"canceled", "lease_lost"}:
            raise ValueError("Неизвестная причина остановки задачи.")
        with self._state_lock:
            # Lost ownership must never be downgraded to an ordinary user cancel.
            if self._reason is None or reason == "lease_lost":
                self._reason = reason
            self.cancel_event.set()

    def _raise_if_stopped(self):
        if self.cancel_event.is_set():
            raise TaskStopped(self.reason or "canceled")

    def checkpoint(self) -> None:
        self._raise_if_stopped()
        if self.checker is not None and not getattr(self._polling, "active", False):
            # The heartbeat thread and effect boundary may poll concurrently.
            with self._poll_lock:
                self._raise_if_stopped()
                self._polling.active = True
                try:
                    state = self.checker()
                    if (not isinstance(state, dict) or type(state.get("active")) is not bool
                            or type(state.get("cancel_requested")) is not bool):
                        self.stop("lease_lost")
                    elif not state["active"]:
                        self.stop("lease_lost")
                    elif state["cancel_requested"]:
                        self.stop("canceled")
                except Exception:
                    # Drivers may put DSNs/credentials in their error messages.
                    self.stop("lease_lost")
                finally:
                    self._polling.active = False
        self._raise_if_stopped()

    @contextmanager
    def activate(self):
        token = _CURRENT.set(self)
        try:
            yield self
        finally:
            _CURRENT.reset(token)


def current_control() -> ExecutionControl | None:
    return _CURRENT.get()


def checkpoint() -> None:
    control = current_control()
    if control is not None:
        control.checkpoint()
