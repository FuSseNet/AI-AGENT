"""Queue workflow composition with real planner/runner and scripted model replies."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from assistant_lab.events import EventLog
from assistant_lab.gateway import GatewayClient, TaskBudget
from assistant_lab.providers import ModelError
from assistant_lab.runtime import JournaledTools, RuntimeConfig
from assistant_lab.storage import Task
from assistant_lab.workflow_tasks import execute_workflow_task, workflow_metadata
from assistant_lab.workflows import WorkflowError, WorkflowResult


def call(identifier, name, **arguments):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": identifier, "type": "function", "function": {
            "name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}]}


def batch_read(paths):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": f"read-{number}", "type": "function", "function": {
            "name": "read_file", "arguments": json.dumps({"path": path})}}
        for number, path in enumerate(paths)]}


def stage(report, paths=("README.md",)):
    return [call("list", "list_files"), batch_read(paths),
            call("save", "save_report", content=report),
            {"role": "assistant", "content": "Отчёт сохранён."}]


def proposal():
    return {"role": "assistant", "content": json.dumps({"steps": [
        {"skill": "project-review", "task": "Опиши первый проект.", "project": "project-1", "depends_on": []},
        {"skill": "project-review", "task": "Опиши второй проект.", "project": "project-2", "depends_on": []},
        {"skill": "compare-materials", "task": "Сравни отчёты.", "project": None, "depends_on": [1, 2]},
    ]}, ensure_ascii=False)}


class WorkflowQueueTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.projects = [self.root / "private-a", self.root / "private-b"]
        for number, project in enumerate(self.projects):
            project.mkdir()
            (project / "README.md").write_text(f"SOURCE_PRIVATE_MARKER_{number}\n", encoding="utf-8")
        self.cfg = RuntimeConfig(self.root, {"ASSISTANT_CONTEXT_TOKENS": "24000"})
        self.log = EventLog(self.root / "events.jsonl")

    def task(self, mode="auto_plan", goal="OWNER_GOAL_MARKER: опиши и сопоставь проекты."):
        now = datetime.now(timezone.utc)
        return Task(str(uuid4()), "owner", str(uuid4()), goal, "running", str(uuid4()),
                    workflow_metadata(self.projects, mode), None, None, now, now)

    def gateway(self, task, responses, max_requests=50):
        gateway = GatewayClient("http://127.0.0.1:8000/v1", "fixture", "fixture-scoped-key",
                                max_tokens=256, task_id=task.id,
                                budget=TaskBudget(max_requests=max_requests))
        self.observed = []
        pending = list(responses)

        def respond(endpoint, payload):
            self.observed.append({"endpoint": endpoint, "payload": deepcopy(payload)})
            self.assertTrue(pending, "Unexpected additional model request")
            item = pending.pop(0)
            if isinstance(item, Exception):
                raise item
            return {"choices": [{"message": item,
                                 "finish_reason": "tool_calls" if item.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}

        gateway._request = Mock(side_effect=respond)
        return gateway, pending

    def test_auto_plan_shares_budget_and_task_while_journaling_isolated_stages(self):
        task = self.task()
        gateway, pending = self.gateway(task, [proposal(), *stage("A_REPORT_MARKER"),
                                              *stage("B_REPORT_MARKER"),
                                              *stage("Сравнение.", ("step-1.md", "step-2.md"))])
        store, wrapped = Mock(), []

        def wrap(tools, step):
            wrapped.append(step.step_id)
            return JournaledTools(tools, store, task, gateway.budget)

        result = execute_workflow_task(task, self.cfg, gateway, self.log, toolset_wrapper=wrap)
        self.assertEqual(result.status, "completed")
        self.assertEqual(pending, [])
        self.assertEqual(wrapped, ["step-1", "step-2", "step-3"])
        self.assertEqual(result.result["planning_requests"], 1)
        self.assertEqual(result.result["stage_model_requests"], 12)
        self.assertEqual(result.result["model_requests"], gateway.budget.requests)
        self.assertEqual(gateway.budget.requests, 13)
        purposes = [r["payload"]["metadata"]["purpose"] for r in self.observed]
        self.assertEqual(purposes, ["planning"] + ["generation"] * 12)
        self.assertEqual({r["payload"]["metadata"]["task_id"] for r in self.observed}, {task.id})
        self.assertEqual(store.begin_operation.call_count, result.result["tool_calls"])
        self.assertEqual(store.finish_operation.call_count, result.result["tool_calls"])
        for index in (1, 5, 9):
            messages = self.observed[index]["payload"]["messages"]
            self.assertEqual(len(messages), 2)
            text = json.dumps(messages, ensure_ascii=False)
            self.assertIn("OWNER_GOAL_MARKER", text)
            for marker in ("SOURCE_PRIVATE_MARKER_0", "SOURCE_PRIVATE_MARKER_1", "A_REPORT_MARKER", "B_REPORT_MARKER"):
                self.assertNotIn(marker, text)
        plan = json.loads((self.root / result.result["plan"]).read_text(encoding="utf-8"))
        self.assertEqual([s["project"] for s in plan["steps"]], ["project-1", "project-2", None])
        self.assertNotIn(str(self.projects[0]), json.dumps(plan))
        self.assertEqual(len(result.result["final_reports"]), 1)
        report = self.root / result.result["final_reports"][0]
        self.assertTrue(report.is_file())
        for number, project in enumerate(self.projects):
            self.assertEqual((project / "README.md").read_text(encoding="utf-8"), f"SOURCE_PRIVATE_MARKER_{number}\n")

    def test_planner_clarification_persists_question_without_running_stages(self):
        task = self.task()
        gateway, pending = self.gateway(task, [{"role": "assistant", "content": '{"clarification":"Какие критерии сравнения?"}'}])
        wrapper = Mock()
        result = execute_workflow_task(task, self.cfg, gateway, self.log, toolset_wrapper=wrapper)
        self.assertEqual(result.status, "waiting_input")
        self.assertEqual(result.error_code, "planning_clarification")
        self.assertEqual(result.result["stages"], [])
        self.assertEqual(pending, [])
        wrapper.assert_not_called()
        output = self.root / result.result["artifact_directory"]
        self.assertEqual([p.name for p in output.iterdir()], ["planning.json"])

    def test_one_task_budget_stops_executor_after_planning_before_next_transport_call(self):
        task = self.task()
        gateway, pending = self.gateway(task, [proposal()], max_requests=1)
        result = execute_workflow_task(task, self.cfg, gateway, self.log)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.result["model_requests"], 1)
        self.assertEqual(len(self.observed), 1)
        self.assertEqual(pending, [])
        self.assertEqual(len(result.result["stages"]), 1)
        self.assertEqual(result.result["stages"][0]["status"], "failed")

    def test_stage_provider_failure_stops_chain_and_keeps_plan_artifact(self):
        task = self.task()
        gateway, _ = self.gateway(task, [proposal(), ModelError("Provider unavailable")])
        result = execute_workflow_task(task, self.cfg, gateway, self.log)
        self.assertEqual(result.status, "failed")
        self.assertEqual(len(result.result["stages"]), 1)
        self.assertTrue((self.root / result.result["plan"]).exists())
        output = self.root / result.result["artifact_directory"]
        self.assertFalse((output / "step-2").exists())
        self.assertEqual(result.result["final_reports"], [])

    def test_saved_report_of_failed_leaf_is_an_artifact_but_not_a_final_result(self):
        task = self.task()
        planned = proposal()
        value = json.loads(planned["content"])
        value["steps"] = value["steps"][:1]
        planned["content"] = json.dumps(value, ensure_ascii=False)
        gateway, _ = self.gateway(task, [planned, *stage("Сохранено до ошибки.")[:3],
                                         ModelError("Failure after report save")])
        result = execute_workflow_task(task, self.cfg, gateway, self.log)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.result["stages"][0]["status"], "failed")
        partial = result.result["stages"][0]["report"]
        self.assertIsNotNone(partial)
        self.assertTrue((self.root / partial).is_file())
        self.assertEqual(result.result["final_reports"], [])

    def test_worker_rechecks_project_grants_before_model_or_artifacts(self):
        task = self.task()
        (self.projects[1] / "README.md").unlink()
        self.projects[1].rmdir()
        gateway, _ = self.gateway(task, [])
        with self.assertRaises(WorkflowError):
            execute_workflow_task(task, self.cfg, gateway, self.log)
        gateway._request.assert_not_called()
        self.assertFalse((self.root / "runs").exists())

    def test_repeat_attempt_never_clobbers_artifacts_and_new_run_has_new_directory(self):
        task = self.task()
        message = {"role": "assistant", "content": '{"clarification":"Уточни цель."}'}
        gateway, _ = self.gateway(task, [message, message])
        first = execute_workflow_task(task, self.cfg, gateway, self.log)
        output = self.root / first.result["artifact_directory"]
        original = (output / "planning.json").read_bytes()
        with self.assertRaises(WorkflowError):
            execute_workflow_task(task, self.cfg, gateway, self.log)
        self.assertEqual(len(self.observed), 1)
        self.assertEqual((output / "planning.json").read_bytes(), original)
        second = execute_workflow_task(replace(task, run_id=str(uuid4())), self.cfg, gateway, self.log)
        self.assertNotEqual(first.result["artifact_directory"], second.result["artifact_directory"])
        self.assertEqual((output / "planning.json").read_bytes(), original)

    def test_compact_result_retains_full_plan_and_answer_in_artifacts(self):
        task = self.task(mode="compare_projects", goal="X" * 32000)
        gateway, _ = self.gateway(task, [])
        answer = "Полный ответ. " * 3000
        outcome = WorkflowResult("completed", answer, (), 0, 0)
        with patch("assistant_lab.workflow_tasks.WorkflowRunner") as runner:
            runner.return_value.run.return_value = outcome
            result = execute_workflow_task(task, self.cfg, gateway, self.log)
        self.assertEqual(result.status, "completed")
        self.assertLess(len(json.dumps(result.result, ensure_ascii=False).encode()), 65_536)
        self.assertLess(len(result.text.encode()), 8192)
        self.assertIn("сокращён", result.text)
        output = self.root / result.result["artifact_directory"]
        self.assertGreater((output / "plan.json").stat().st_size, 65_536)
        self.assertEqual(json.loads((output / "result.json").read_text(encoding="utf-8"))["text"], answer)
        gateway._request.assert_not_called()


if __name__ == "__main__":
    unittest.main()
