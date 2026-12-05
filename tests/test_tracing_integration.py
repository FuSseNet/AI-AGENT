"""Focused app tracing checks; no Phoenix, database or real model required."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock
from uuid import uuid4

from assistant_lab.events import EventLog
from assistant_lab.gateway import GatewayClient, TaskBudget
from assistant_lab.providers import ModelError
from assistant_lab.runtime import JournaledTools, RuntimeConfig
from assistant_lab.storage import Task
from assistant_lab.telemetry import TracingHandle, _otlp_request, span
from assistant_lab.workflow_tasks import execute_workflow_task, workflow_metadata
from test_workflow_tasks import proposal, stage

try:
    import opentelemetry.sdk.trace  # noqa: F401
    _SDK = True
except ImportError:
    _SDK = False


@unittest.skipUnless(_SDK, "Install optional tracing dependencies")
class TracingIntegrationTests(unittest.TestCase):
    def setUp(self):
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider(resource=Resource({
            "service.name": "assistant-lab", "openinference.project.name": "integration-test"}),
            shutdown_on_exit=False)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.handle = TracingHandle(self.provider, secrets=("fixture-scoped-key",), exporter=self.exporter)
        self.addCleanup(self.handle.shutdown)

    def gateway(self, task_id="fixture-task", base_url="http://127.0.0.1:8000/v1", recorder=None):
        return GatewayClient(base_url, "fixture-model", "fixture-scoped-key", max_tokens=256,
                             task_id=task_id, budget=TaskBudget(), recorder=recorder)

    def assert_private_data_absent(self, spans, markers):
        serialized = "\n".join(item.to_json() for item in spans)
        encoded = _otlp_request(spans, secrets=("fixture-scoped-key",))
        for marker in markers:
            self.assertNotIn(marker, serialized)
            self.assertNotIn(marker.encode("utf-8"), encoded)
        for item in spans:
            self.assertEqual(item.events, ())
            self.assertFalse(item.status.description)
        return encoded

    def test_planner_and_three_stages_share_one_trace_without_payloads_or_double_usage(self):
        projects = [self.root / "project-a", self.root / "project-b"]
        source_markers = ["SOURCE_PRIVATE_MARKER_0", "SOURCE_PRIVATE_MARKER_1"]
        for project, marker in zip(projects, source_markers):
            project.mkdir()
            (project / "README.md").write_text(marker + "\n", encoding="utf-8")
        now = datetime.now(timezone.utc)
        task = Task(str(uuid4()), "fixture-owner", str(uuid4()), "OWNER_GOAL_MARKER: сравни проекты.",
                    "running", str(uuid4()), workflow_metadata(projects, "auto_plan"), None, None, now, now)
        cfg = RuntimeConfig(self.root, {"ASSISTANT_CONTEXT_TOKENS": "24000"})
        log = EventLog(self.root / "events.jsonl")
        gateway = self.gateway(task.id, recorder=lambda record: log.emit("gateway_request", **record))
        replies = [proposal(), *stage("REPORT_PRIVATE_A"), *stage("REPORT_PRIVATE_B"),
                   *stage("REPORT_PRIVATE_COMPARISON", ("step-1.md", "step-2.md"))]
        observed = []

        def respond(endpoint, payload):
            observed.append(deepcopy(payload))
            reply = replies.pop(0)
            return {"choices": [{"message": reply,
                                 "finish_reason": "tool_calls" if reply.get("tool_calls") else "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12}}

        gateway._request = Mock(side_effect=respond)
        store = Mock()
        with self.handle.activate(), span("task.execute", kind="AGENT", attributes={
                "task_id": task.id, "run_id": task.run_id}):
            result = execute_workflow_task(task, cfg, gateway, log,
                toolset_wrapper=lambda tools, step: JournaledTools(tools, store, task, gateway.budget))
        self.assertEqual(result.status, "completed")
        self.assertEqual(replies, [])
        spans = self.exporter.get_finished_spans()
        self.assertEqual(len({s.context.trace_id for s in spans}), 1)
        by_id = {s.context.span_id: s for s in spans}
        named = lambda name: [s for s in spans if s.name == name]
        root = named("task.execute")[0]
        self.assertIsNone(root.parent)
        self.assertEqual(named("planner.plan")[0].parent.span_id, root.context.span_id)
        workflow = named("workflow.run")[0]
        self.assertEqual(workflow.parent.span_id, root.context.span_id)
        self.assertEqual(len(named("workflow.stage")), 3)
        for item in named("workflow.stage"):
            self.assertEqual(item.parent.span_id, workflow.context.span_id)
        self.assertEqual(len(named("agent.run")), 3)
        self.assertTrue(all(by_id[item.parent.span_id].name == "workflow.stage" for item in named("agent.run")))
        requests = named("gateway.request")
        self.assertEqual(len(requests), 13)
        self.assertEqual(sum(s.attributes.get("llm.token_count.total", 0) for s in spans), 13 * 12)
        self.assertTrue(all("llm.token_count.total" not in s.attributes for s in spans if s.name != "gateway.request"))
        planning = [s for s in requests if s.attributes.get("assistant.purpose") == "planning"]
        self.assertEqual(len(planning), 1)
        self.assertEqual(by_id[planning[0].parent.span_id].name, "planner.plan")
        self.assertTrue(all(by_id[s.parent.span_id].name == "agent.step" for s in requests if s not in planning))
        tools = named("tool.execute")
        self.assertEqual(len(tools), result.result["tool_calls"])
        self.assertEqual(store.begin_operation.call_count, len(tools))
        self.assertTrue(all(by_id[s.parent.span_id].name == "agent.run" for s in tools))
        records = [json.loads(line) for line in log.path.read_text(encoding="utf-8").splitlines()]
        gateway_records = [r for r in records if r["event"] == "gateway_request"]
        self.assertEqual(len(gateway_records), 13)
        for record in gateway_records:
            traced = by_id[int(record["span_id"], 16)]
            self.assertEqual(traced.name, "gateway.request")
            self.assertEqual(record["trace_id"], f"{root.context.trace_id:032x}")
            self.assertEqual(record["request_id"], traced.attributes["assistant.request_id"])
        self.assert_private_data_absent(spans, [task.goal, "OWNER_GOAL_MARKER", *source_markers,
            "REPORT_PRIVATE_A", "REPORT_PRIVATE_B", "REPORT_PRIVATE_COMPARISON", "fixture-scoped-key"])

    def test_real_urllib_transport_propagates_only_current_gateway_traceparent(self):
        captured = {}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_POST(self):
                captured["headers"] = {key.lower(): value for key, value in self.headers.items()}
                captured["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                raw = json.dumps({"choices": [{"finish_reason": "stop", "message": {
                    "role": "assistant", "content": "RESPONSE_PRIVATE_MARKER"}}],
                    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            gateway = self.gateway(base_url=f"http://127.0.0.1:{server.server_port}/v1")
            with self.handle.activate(), span("task.execute", kind="AGENT"):
                result = gateway.complete_result([{"role": "user", "content": "HTTP_PRIVATE_INPUT"}], [])
            self.assertEqual(result.message["content"], "RESPONSE_PRIVATE_MARKER")
            spans = self.exporter.get_finished_spans()
            request = next(s for s in spans if s.name == "gateway.request")
            expected = f"00-{request.context.trace_id:032x}-{request.context.span_id:016x}-01"
            self.assertEqual(captured["headers"]["traceparent"], expected)
            self.assertNotIn("baggage", captured["headers"])
            self.assertNotIn("tracestate", captured["headers"])
            self.assertEqual(captured["body"]["metadata"]["request_id"], result.request_id)
            self.assert_private_data_absent(spans, ["HTTP_PRIVATE_INPUT", "RESPONSE_PRIVATE_MARKER", "fixture-scoped-key"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_truncated_generation_marks_request_error_without_recording_response_or_exception(self):
        from opentelemetry.trace import StatusCode
        gateway = self.gateway()
        gateway._request = Mock(return_value={"choices": [{"finish_reason": "length", "message": {
            "role": "assistant", "content": "INCOMPLETE_PRIVATE_RESPONSE"}}],
            "usage": {"prompt_tokens": 6, "completion_tokens": 2, "total_tokens": 8}})
        with self.handle.activate(), self.assertRaises(ModelError):
            with span("task.execute", kind="AGENT"):
                gateway.complete_result([{"role": "user", "content": "FAILURE_PRIVATE_PROMPT"}], [])
        spans = self.exporter.get_finished_spans()
        request = next(s for s in spans if s.name == "gateway.request")
        self.assertEqual(request.status.status_code, StatusCode.ERROR)
        self.assertEqual(request.attributes["llm.token_count.total"], 8)
        self.assertEqual(request.attributes["assistant.status"], "response_received")
        self.assert_private_data_absent(spans, ["INCOMPLETE_PRIVATE_RESPONSE", "FAILURE_PRIVATE_PROMPT",
                                               "fixture-scoped-key"])
        # A provider/transport exception can contain arbitrary private text;
        # the context manager must still produce only a generic error status.
        self.exporter.clear()
        gateway._request.side_effect = RuntimeError("PRIVATE_EXCEPTION_WITH_UPSTREAM_BODY")
        with self.handle.activate(), self.assertRaises(RuntimeError):
            with span("task.execute", kind="AGENT"):
                gateway.complete_result([{"role": "user", "content": "SECOND_PRIVATE_PROMPT"}], [])
        failed = self.exporter.get_finished_spans()
        self.assertTrue(all(s.status.status_code == StatusCode.ERROR for s in failed))
        self.assert_private_data_absent(failed, ["PRIVATE_EXCEPTION_WITH_UPSTREAM_BODY",
                                                "SECOND_PRIVATE_PROMPT", "fixture-scoped-key"])


if __name__ == "__main__":
    unittest.main()
