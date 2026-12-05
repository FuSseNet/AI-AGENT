"""Service contract tests with a store double; persistence is tested separately."""

from dataclasses import replace
from contextlib import contextmanager
from datetime import datetime, timezone
import unittest
from unittest.mock import Mock
from uuid import uuid4

from assistant_lab.service import AssistantService, ExecutionOutcome
from assistant_lab.storage import PostgresStore, Task
from assistant_lab.task_control import current_control


class ServiceTests(unittest.TestCase):
    def setUp(self):
        now = datetime.now(timezone.utc)
        self.task = Task(str(uuid4()), "owner", str(uuid4()), "Новая задача", "running",
                         str(uuid4()), {}, None, None, now, now)
        self.store = Mock(spec=PostgresStore)
        self.store.claim_task.return_value = self.task
        self.store.history.return_value = [{"role": "user", "content": "Раньше"},
                                           {"role": "assistant", "content": "Прошлый ответ"}]
        self.store.recover_expired.return_value = []
        self.store.heartbeat.return_value = {"active": True, "cancel_requested": False}
        self.store.prepare_attempt.return_value = (self.store.history.return_value, self.task.goal)
        self.guard = Mock()
        @contextmanager
        def guarded(*args):
            yield self.guard
        self.store.run_guard.side_effect = guarded
        self.store.finish_task.side_effect = lambda owner, task_id, status, result=None, error_code=None, **kw: replace(
            self.task, status=status, result=result, error_code=error_code)
        self.service = AssistantService(self.store)

    def test_executor_gets_previous_history_without_duplicate_goal(self):
        events = []
        def prepare(*args):
            events.append("persist_user")
            return self.store.history.return_value, self.task.goal
        self.store.prepare_attempt.side_effect = prepare

        def execute(task, history):
            self.assertEqual(task, self.task)
            self.assertEqual(events, ["persist_user"])
            self.assertEqual([m["content"] for m in history], ["Раньше", "Прошлый ответ"])
            return "Готово"

        done = self.service.tick(execute, "owner")
        self.assertEqual(done.status, "completed")
        self.store.prepare_attempt.assert_called_once_with("owner", self.task.id, self.task.run_id)
        self.store.finish_task.assert_called_once_with(
            "owner", self.task.id, "completed", {"text": "Готово"}, None,
            expected_run_id=self.task.run_id, assistant_text="Готово")

    def test_empty_queue_does_not_invoke_model_or_add_history(self):
        self.store.claim_task.return_value = None
        execute = Mock()
        self.assertIsNone(self.service.tick(execute, "owner"))
        execute.assert_not_called()
        self.store.history.assert_not_called()
        self.store.append_message.assert_not_called()
        self.store.prepare_attempt.assert_not_called()

    def test_failed_executor_does_not_store_exception_or_retry(self):
        executor = Mock(side_effect=RuntimeError("Authorization: SECRET"))
        done = self.service.tick(executor, "owner")
        self.assertEqual(done.status, "failed")
        self.assertEqual(done.error_code, "execution_failed")
        self.assertIsNone(done.result)
        self.assertEqual(executor.call_count, 1)
        self.assertNotIn("SECRET", str(self.store.finish_task.call_args))

    def test_waiting_input_and_opaque_result_are_preserved(self):
        executor = Mock(return_value=ExecutionOutcome("waiting_input", "Какой проект?", result={"question": "project"}))
        done = self.service.tick(executor)
        self.assertEqual(done.status, "waiting_input")
        self.assertEqual(done.result, {"question": "project"})

    def test_interrupt_records_interrupted_attempt(self):
        with self.assertRaises(KeyboardInterrupt):
            self.service.tick(Mock(side_effect=KeyboardInterrupt()))
        self.store.finish_task.assert_called_once_with(
            "owner", self.task.id, "interrupted", error_code="worker_interrupted",
            expected_run_id=self.task.run_id)

    def test_invalid_executor_result_is_not_success(self):
        for value in (None, {}, ExecutionOutcome("queued", "Later"), ExecutionOutcome("completed", ""),
                      ExecutionOutcome("completed", "Done", result={"not_json": object()})):
            with self.subTest(value=type(value).__name__):
                self.store.finish_task.reset_mock()
                done = self.service.tick(Mock(return_value=value))
                self.assertEqual(done.status, "failed")

    def test_cancel_after_executor_failure_is_not_saved_as_generic_failure(self):
        def execute(task, history):
            current_control().stop("canceled")
            return ExecutionOutcome("failed", "Модель недоступна.")
        done = self.service.tick(execute, "owner")
        self.assertEqual(done.status, "canceled")
        self.assertEqual(done.error_code, "cancel_requested")
        self.assertNotIn("Модель недоступна", done.result["text"])

    def test_lost_guard_stops_before_executor_or_input_persistence(self):
        self.guard.check.side_effect = RuntimeError("PRIVATE_CONNECTION_DATA")
        execute = Mock()
        done = self.service.tick(execute, "owner")
        self.assertEqual(done.status, "interrupted")
        self.assertEqual(done.error_code, "worker_lease_lost")
        self.store.prepare_attempt.assert_not_called()
        execute.assert_not_called()
        self.assertNotIn("PRIVATE_CONNECTION_DATA", str(self.store.finish_task.call_args))


if __name__ == "__main__":
    unittest.main()
