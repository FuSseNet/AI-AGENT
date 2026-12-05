"""Stop/fencing boundaries: no additional effects after canceled responses."""
import json
import os
from pathlib import Path
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace
from uuid import uuid4

from assistant_lab.agent import AgentRunner
from assistant_lab.gateway import BudgetExceeded, GatewayClient, TaskBudget
from assistant_lab.providers import ModelError
from assistant_lab.planner import ModelPlanner
from assistant_lab.workflows import WorkflowRunner
from assistant_lab.sandbox import (CommandResult, DockerSandbox, SandboxError,
                                   SnapshotManager, cleanup_run_containers)
from assistant_lab.task_control import ExecutionControl, TaskStopped, checkpoint, current_control


class ControlTests(unittest.TestCase):
    def test_context_is_scoped_and_restored_after_stop(self):
        first, second = ExecutionControl(), ExecutionControl()
        self.assertIsNone(current_control())
        with first.activate():
            self.assertIs(current_control(), first)
            with second.activate():
                second.stop()
                with self.assertRaises(TaskStopped) as caught:
                    checkpoint()
                self.assertEqual(caught.exception.reason, "canceled")
            self.assertIs(current_control(), first)
            checkpoint()
        self.assertIsNone(current_control())

    def test_database_checks_fail_closed_without_exception_payload(self):
        for state in (None, {}, {"active": True, "cancel_requested": 1},
                      {"active": False, "cancel_requested": False}):
            with self.subTest(state=state):
                control = ExecutionControl(lambda: state)
                with self.assertRaises(TaskStopped) as caught:
                    control.checkpoint()
                self.assertEqual(caught.exception.reason, "lease_lost")
        control = ExecutionControl(Mock(side_effect=RuntimeError("SECRET_DSN")))
        with self.assertRaises(TaskStopped) as caught:
            control.checkpoint()
        self.assertNotIn("SECRET_DSN", str(caught.exception))

    def test_persisted_cancel_checked_before_effect(self):
        control = ExecutionControl(lambda: {"active": True, "cancel_requested": True})
        with self.assertRaises(TaskStopped) as caught:
            control.checkpoint()
        self.assertEqual(caught.exception.reason, "canceled")
        self.assertTrue(control.cancel_event.is_set())

    def test_lost_lease_has_precedence_and_stop_does_not_poll_again(self):
        checker = Mock(return_value={"active": True, "cancel_requested": False})
        control = ExecutionControl(checker)
        control.stop()
        control.stop("lease_lost")
        control.stop()
        with self.assertRaises(TaskStopped) as caught:
            control.checkpoint()
        self.assertEqual(caught.exception.reason, "lease_lost")
        checker.assert_not_called()

    def test_reentrant_checker_cannot_deadlock(self):
        control = ExecutionControl()
        control.checker = lambda: (control.checkpoint() or {"active": True, "cancel_requested": False})
        control.checkpoint()


class ModelEffectBoundaryTests(unittest.TestCase):
    def tools(self):
        tools = Mock()
        tools.definitions = [{"type": "function", "function": {"name": "write_file", "parameters": {"type": "object"}}}]
        return tools

    @staticmethod
    def calls(*identifiers):
        return {"role": "assistant", "content": None, "tool_calls": [
            {"id": identifier, "type": "function", "function": {"name": "write_file", "arguments": "{}"}}
            for identifier in identifiers]}

    def test_canceled_task_never_calls_model(self):
        control, model, tools = ExecutionControl(), Mock(), self.tools()
        control.stop()
        with control.activate(), self.assertRaises(TaskStopped):
            AgentRunner(model, tools, Mock()).run("goal")
        model.complete.assert_not_called()
        tools.execute.assert_not_called()

    def test_cancel_during_model_call_discards_tool_response(self):
        control, model, tools = ExecutionControl(), Mock(), self.tools()
        model.complete.side_effect = lambda *a: (control.stop() or self.calls("one"))
        with control.activate(), self.assertRaises(TaskStopped):
            AgentRunner(model, tools, Mock()).run("goal")
        self.assertEqual(model.complete.call_count, 1)
        tools.execute.assert_not_called()

    def test_cancel_in_tool_batch_prevents_second_effect_and_model_step(self):
        control, model, tools = ExecutionControl(), Mock(), self.tools()
        model.complete.return_value = self.calls("one", "two")
        tools.execute.side_effect = lambda *a: (control.stop() or {"ok": True})
        with control.activate(), self.assertRaises(TaskStopped):
            AgentRunner(model, tools, Mock()).run("goal")
        self.assertEqual(tools.execute.call_count, 1)
        self.assertEqual(model.complete.call_count, 1)

    def test_completed_http_usage_persisted_before_cancel_is_raised(self):
        control, records = ExecutionControl(), []
        client = GatewayClient("http://127.0.0.1:4000/v1", "fixture", "fixture-key", recorder=records.append)
        response = {"usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
                    "choices": [{"message": {"role": "assistant", "content": "unused"}}]}
        with patch.object(client, "_request", side_effect=lambda *a: (control.stop() or response)):
            with control.activate(), self.assertRaises(TaskStopped):
                client.complete([], [])
        self.assertEqual(client.budget.known_tokens, 5)
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["total_tokens"], 5)
        self.assertEqual(records[0]["status"], "response_received")

    def test_failed_http_usage_remains_unknown_when_canceled(self):
        control, records = ExecutionControl(), []
        client = GatewayClient("http://127.0.0.1:4000/v1", "fixture", "fixture-key", recorder=records.append)
        def fail(*args):
            control.stop()
            raise ModelError("Safe transport failure")
        with patch.object(client, "_request", side_effect=fail), control.activate(), self.assertRaises(TaskStopped):
            client.complete([], [])
        self.assertEqual(client.budget.unknown_requests, 1)
        self.assertIsNone(records[0]["total_tokens"])

    def test_continuation_budget_retains_known_and_unknown_charges(self):
        budget = TaskBudget(max_requests=2, max_tokens=100)
        budget.restore_usage([{"usage_known": True, "reserved_tokens": 20, "total_tokens": 4},
                              {"usage_known": False, "reserved_tokens": 30, "total_tokens": None}])
        self.assertEqual((budget.requests, budget.charged_tokens, budget.known_tokens, budget.unknown_requests),
                         (2, 34, 4, 1))
        with self.assertRaises(BudgetExceeded):
            budget.reserve(1)
        with self.assertRaises(ModelError):
            budget.restore_usage([])

    def test_invalid_prior_usage_never_resets_budget_to_zero(self):
        for record in ({"usage_known": False}, {"usage_known": True, "reserved_tokens": 5, "total_tokens": True},
                       {"usage_known": False, "reserved_tokens": -1}, {"reserved_tokens": 5}):
            with self.subTest(record=record), self.assertRaises(ModelError):
                TaskBudget().restore_usage([record])

    def test_planner_does_not_retry_invalid_response_after_cancel(self):
        control, model, registry = ExecutionControl(), Mock(), Mock()
        registry.report_skills.return_value = [SimpleNamespace(name="project-review", description="Review")]
        model.complete.side_effect = lambda *a: (control.stop() or {"role": "assistant", "content": "invalid JSON"})
        with tempfile.TemporaryDirectory() as temporary, control.activate(), self.assertRaises(TaskStopped):
            ModelPlanner(model, registry, Mock()).plan("goal", [Path(temporary)])
        self.assertEqual(model.complete.call_count, 1)

    def test_stopped_workflow_does_not_prepare_stage_or_call_model(self):
        control, model, registry = ExecutionControl(), Mock(), Mock()
        control.stop()
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "output"
            with control.activate(), self.assertRaises(TaskStopped):
                WorkflowRunner(model, registry, Mock(), output).run([])
            self.assertFalse(output.exists())
        model.complete.assert_not_called()
        registry.list_skills.assert_not_called()


class ContainerControlTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        source = root / "project"
        source.mkdir()
        (source / "README.md").write_text("before", encoding="utf-8")
        self.manager = SnapshotManager(root / "snapshots")
        self.snapshot = self.manager.create(source, mode="edit")

    def test_labels_and_shared_cancel_event_are_applied(self):
        control = ExecutionControl(run_id=str(uuid4()), task_id=str(uuid4()))
        calls = []
        def process(argv, **kwargs):
            calls.append((argv, kwargs))
            if argv[1:3] == ["image", "inspect"]:
                return CommandResult(0, "sha256:" + "a" * 64 + " linux\n", "")
            return CommandResult(0, "", "")
        with patch("assistant_lab.sandbox._process", side_effect=process), control.activate():
            backend = DockerSandbox(self.manager, self.snapshot.task_id)
            self.assertIs(backend.cancel, control.cancel_event)
            self.assertTrue(backend.shell("pwd")["ok"])
        create = next(argv for argv, _ in calls if argv[1] == "create")
        self.assertIn("assistant_lab.run_id=" + control.run_id, create)
        self.assertIn("assistant_lab.task_id=" + control.task_id, create)

    def test_stop_after_create_removes_container_without_starting_it(self):
        control, calls = ExecutionControl(), []
        def process(argv, **kwargs):
            calls.append(argv)
            if argv[1:3] == ["image", "inspect"]:
                return CommandResult(0, "sha256:" + "a" * 64 + " linux\n", "")
            if argv[1] == "create":
                control.stop()
            return CommandResult(0, "", "")
        with patch("assistant_lab.sandbox._process", side_effect=process), control.activate(), self.assertRaises(TaskStopped):
            DockerSandbox(self.manager, self.snapshot.task_id).shell("pwd")
        self.assertFalse(any(argv[1] == "start" for argv in calls))
        self.assertTrue(any(argv[1:3] == ["rm", "-f"] for argv in calls))

    def test_recovery_cleanup_is_filtered_and_rejects_untrusted_ids(self):
        run_id = str(uuid4())
        container = "a" * 64
        with patch("assistant_lab.sandbox._process", side_effect=[CommandResult(0, container + "\n", ""),
                                                                 CommandResult(0, container, "")]) as process:
            self.assertTrue(cleanup_run_containers(run_id))
        self.assertEqual(process.call_args_list[0].args[0][-1], "label=assistant_lab.run_id=" + run_id)
        self.assertEqual(process.call_args_list[1].args[0], ["docker", "rm", "-f", container])
        with patch("assistant_lab.sandbox._process", return_value=CommandResult(0, "--all\n", "")) as process:
            self.assertFalse(cleanup_run_containers(run_id))
            self.assertEqual(process.call_count, 1)
        with patch("assistant_lab.sandbox._process") as process, self.assertRaises(SandboxError):
            cleanup_run_containers("--all")
        process.assert_not_called()


@unittest.skipUnless(os.environ.get("ASSISTANT_SANDBOX_DOCKER_TESTS") == "1", "Requires real sandbox Docker image")
class RealContainerCancellationTests(unittest.TestCase):
    def test_cancel_stops_active_container_and_preserves_partial_work_copy(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "project"
            source.mkdir()
            (source / "README.md").write_text("before", encoding="utf-8")
            manager = SnapshotManager(root / "snapshots")
            snapshot = manager.create(source, mode="edit")
            control = ExecutionControl(run_id=str(uuid4()), task_id=str(uuid4()))
            stopped = []
            def execute():
                with control.activate():
                    try:
                        DockerSandbox(manager, snapshot.task_id).shell("echo started > marker.txt; sleep 60")
                    except TaskStopped as error:
                        stopped.append(error.reason)
            thread = threading.Thread(target=execute, daemon=True)
            thread.start()
            try:
                deadline = time.monotonic() + 15
                while not (snapshot.work / "marker.txt").exists() and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue((snapshot.work / "marker.txt").exists())
                control.stop()
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive())
                self.assertEqual(stopped, ["canceled"])
                self.assertEqual((source / "README.md").read_text(encoding="utf-8"), "before")
                self.assertFalse((source / "marker.txt").exists())
            finally:
                control.stop()
                thread.join(timeout=20)
                self.assertTrue(cleanup_run_containers(control.run_id))


if __name__ == "__main__":
    unittest.main()
