"""Persisted planner clarification through the actual queue/runtime boundary.

Only the model transport is scripted. PostgreSQL, usage, native file tools and
attempt artifacts are real; no external model or Telegram API is contacted.
"""
from copy import deepcopy
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

from assistant_lab.runtime import RuntimeConfig, build_service
from assistant_lab.storage import PostgresStore
from assistant_lab.workflow_tasks import workflow_metadata
from test_workflow_tasks import stage


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"),
                     "Requires explicitly selected disposable PostgreSQL")
class WorkflowResumePostgresTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory(prefix="workflow-resume-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "approved-project"
        self.project.mkdir()
        self.source = "A synthetic Java project built with Gradle.\n"
        (self.project / "README.md").write_text(self.source, encoding="utf-8")
        self.store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.store.initialize_schema()
        # A real installation may already have the Telegram numbering trigger.
        # It must not make otherwise valid workflow grants fail validation.
        schema = Path(__file__).resolve().parents[1] / "assistant_lab/channels/telegram/schema.sql"
        with self.store.connection() as conn:
            conn.execute("SELECT pg_advisory_xact_lock(724816203)")
            conn.execute(schema.read_text(encoding="utf-8"))
        self.owner = "workflow-resume-test-" + str(uuid4())
        self.addCleanup(self.clean)
        self.goal = "Describe the approved project and save a review."
        self.question = "Which aspect should the review focus on?"
        self.answer = "Focus on Java and Gradle; keep the original project scope."
        self.values = {
            "ASSISTANT_DATABASE_URL": os.environ["ASSISTANT_TEST_DATABASE_URL"],
            "ASSISTANT_GATEWAY_URL": "http://127.0.0.1:8000/v1",
            "ASSISTANT_MODEL": "scripted-local-model",
            "ASSISTANT_API_KEY": "fixture-scoped-key",
            "ASSISTANT_TRACING_ENABLED": "false",
            "ASSISTANT_CONTEXT_TOKENS": "24000",
            "ASSISTANT_MAX_TOKENS": "256",
        }
        self.requests = []

    def clean(self):
        with self.store.connection() as conn:
            conn.execute("DELETE FROM assistant_lab.tg_cards WHERE task_id IN "
                         "(SELECT id FROM assistant_lab.tasks WHERE owner_id=%s)", (self.owner,))
            for table in ("tg_delivery", "tg_topics", "tg_owner", "operations", "model_usage",
                          "messages", "runs", "tasks", "conversations", "memories"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (self.owner,))

    def service(self, max_requests=50):
        values = {**self.values, "ASSISTANT_TASK_MAX_REQUESTS": str(max_requests)}
        return build_service(RuntimeConfig(self.root, values))

    def responses(self, messages):
        pending = list(messages)

        def respond(client, endpoint, payload=None):
            self.assertEqual(endpoint, "/chat/completions")
            self.assertIsNotNone(payload)
            self.requests.append(deepcopy(payload))
            self.assertTrue(pending, "Unexpected additional model transport call")
            message = pending.pop(0)
            return {"choices": [{"message": message,
                                 "finish_reason": "tool_calls" if message.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}

        return respond, pending

    def replies(self, include_stage=True):
        replies = [
            {"role": "assistant", "content": json.dumps({"clarification": self.question})},
            {"role": "assistant", "content": json.dumps({"steps": [{
                "skill": "project-review", "task": "Describe Java and the Gradle build.",
                "project": "project-1", "depends_on": []}]})},
        ]
        return replies + (stage("This fixture uses Java and Gradle.") if include_stage else [])

    def start_and_answer(self, service, executor):
        conversation = service.new_conversation(self.owner)
        metadata = {**workflow_metadata([self.project], "auto_plan"), "source": "tui"}
        original = service.submit(self.owner, conversation.id, self.goal, metadata)
        self.assertIs(type(original.metadata.get("turn_number")), int)
        waiting = service.tick(executor, self.owner)
        self.assertEqual(waiting.id, original.id)
        self.assertEqual(waiting.status, "waiting_input")
        self.assertEqual(waiting.result["stages"], [])
        first_directory = self.root / waiting.result["artifact_directory"]
        first_artifact = (first_directory / "planning.json").read_bytes()
        self.assertEqual(sorted(path.name for path in first_directory.iterdir()), ["planning.json"])
        resumed = service.answer(self.owner, original.id, self.answer)
        self.assertEqual(resumed.id, original.id)
        self.assertEqual(resumed.goal, self.goal)
        self.assertEqual(resumed.metadata, original.metadata)
        self.assertEqual(resumed.status, "queued")
        self.assertEqual(resumed.input_revision, 1)
        return conversation, original, waiting, first_directory, first_artifact

    def test_clarification_resumes_same_workflow_preserving_grants_usage_and_artifacts(self):
        service, executor = self.service()
        respond, pending = self.responses(self.replies())
        with patch("assistant_lab.gateway.GatewayClient._request", new=respond):
            conversation, original, waiting, first_directory, first_artifact = self.start_and_answer(service, executor)
            completed = service.tick(executor, self.owner)

        self.assertEqual(completed.status, "completed", completed.error_code)
        self.assertEqual(completed.id, original.id)
        self.assertNotEqual(completed.run_id, waiting.run_id)
        self.assertEqual(completed.goal, original.goal)
        self.assertEqual(completed.metadata, original.metadata)
        self.assertEqual(len(service.list_tasks(self.owner)), 1)
        self.assertEqual(pending, [])
        self.assertEqual(completed.result["model_requests"], 6)
        self.assertEqual(completed.result["tool_calls"], 3)
        usage = self.store.usage(self.owner, original.id)
        self.assertEqual(len(usage), 6)
        self.assertEqual([row["purpose"] for row in usage], ["planning", "planning"] + ["generation"] * 4)
        self.assertEqual({row["run_id"] for row in usage}, {waiting.run_id, completed.run_id})
        self.assertEqual(sum(row["total_tokens"] for row in usage), 72)
        self.assertEqual({request["metadata"]["task_id"] for request in self.requests}, {original.id})

        history = service.history(self.owner, conversation.id)
        self.assertEqual([row["role"] for row in history], ["user", "assistant", "user", "assistant"])
        self.assertEqual([row["content"] for row in history[:3]], [self.goal, self.question, self.answer])
        planning = [json.loads(request["messages"][1]["content"]) for request in self.requests[:2]]
        self.assertNotIn("clarifications", planning[0])
        self.assertEqual(planning[1]["owner_goal"], self.goal)
        self.assertEqual(planning[1]["clarifications"], [
            {"revision": 1, "question": self.question, "answer": self.answer}])
        self.assertEqual(planning[0]["projects"], planning[1]["projects"])
        self.assertEqual(planning[1]["projects"], [{"alias": "project-1", "name": self.project.name}])
        for context in planning:
            self.assertNotIn(str(self.project), json.dumps(context))
        self.assertIn(self.answer, self.requests[2]["messages"][1]["content"])

        second_directory = self.root / completed.result["artifact_directory"]
        self.assertNotEqual(second_directory, first_directory)
        self.assertEqual((first_directory / "planning.json").read_bytes(), first_artifact)
        self.assertTrue((second_directory / "plan.json").is_file())
        self.assertTrue((second_directory / "result.json").is_file())
        self.assertEqual(len(completed.result["final_reports"]), 1)
        self.assertTrue((self.root / completed.result["final_reports"][0]).is_file())
        self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), self.source)

    def test_resuming_cannot_reset_request_budget_after_two_planning_calls(self):
        service, executor = self.service(max_requests=2)
        respond, pending = self.responses(self.replies(include_stage=False))
        with patch("assistant_lab.gateway.GatewayClient._request", new=respond):
            _, original, waiting, first_directory, first_artifact = self.start_and_answer(service, executor)
            failed = service.tick(executor, self.owner)

        self.assertEqual(failed.id, original.id)
        self.assertEqual(failed.status, "failed")
        self.assertEqual(pending, [])
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(failed.result["model_requests"], 2)
        self.assertEqual(failed.result["tool_calls"], 0)
        self.assertEqual(failed.result["stages"][0]["status"], "failed")
        self.assertEqual(failed.result["final_reports"], [])
        self.assertEqual(len(self.store.usage(self.owner, original.id)), 2)
        self.assertEqual((first_directory / "planning.json").read_bytes(), first_artifact)
        self.assertNotEqual(failed.run_id, waiting.run_id)
        with self.store.connection() as conn:
            operation_count = conn.execute("SELECT count(*) AS n FROM assistant_lab.operations WHERE task_id=%s::uuid",
                                           (original.id,)).fetchone()["n"]
        self.assertEqual(operation_count, 0)


if __name__ == "__main__":
    unittest.main()
