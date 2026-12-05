"""Metadata boundary tests; no Phoenix, Unsloth, PostgreSQL or full regression."""
from __future__ import annotations

from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import patch

from assistant_lab.config import ConfigError
from assistant_lab.telemetry import (SafeOTLPExporter, TracingHandle, _otlp_request,
                                    configure_tracing, current_ids, inject_headers,
                                    set_current_attributes, span)


try:
    _SDK = importlib.util.find_spec("opentelemetry.sdk") is not None
except ModuleNotFoundError:
    _SDK = False


class OptionalTelemetryTests(unittest.TestCase):
    def test_off_mode_imports_and_runs_without_site_packages(self):
        root = str(Path(__file__).resolve().parents[1])
        code = ("import sys;sys.path.insert(0," + repr(root) + ");"
                "from assistant_lab.telemetry import configure_tracing,span,current_ids,inject_headers;"
                "h=configure_tracing({});"
                "assert not h.enabled;assert not current_ids();assert not inject_headers();"
                "assert not any(k.startswith('opentelemetry') for k in sys.modules)")
        result = subprocess.run([sys.executable, "-S", "-c", code], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_enable_flag_and_endpoint_are_explicit(self):
        with self.assertRaises(ConfigError):
            configure_tracing({"ASSISTANT_TRACING_ENABLED": "sometimes"})
        for endpoint in ("http://remote.example/v1/traces", "http://localhost/v1/traces?key=SECRET",
                         "http://username:SECRET@localhost/v1/traces", "http://127.0.0.1:0/v1/traces",
                         "http://localhost:6006/wrong", "http://localhost:6006/v1/traces#secret"):
            with self.subTest(endpoint=endpoint), self.assertRaises(ConfigError):
                configure_tracing({"ASSISTANT_TRACING_ENABLED": "true", "ASSISTANT_OTLP_ENDPOINT": endpoint})


@unittest.skipUnless(_SDK, "Install optional tracing dependencies")
class TelemetrySpanTests(unittest.TestCase):
    def setUp(self):
        from opentelemetry.sdk.resources import Resource
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import SimpleSpanProcessor
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        self.exporter = InMemorySpanExporter()
        self.provider = TracerProvider(resource=Resource({"service.name": "assistant-lab",
                    "openinference.project.name": "test-project"}), shutdown_on_exit=False)
        self.provider.add_span_processor(SimpleSpanProcessor(self.exporter))
        self.handle = TracingHandle(self.provider, secrets=("SECRET_KEY",), exporter=self.exporter)
        self.addCleanup(self.handle.shutdown)

    def finished(self):
        return self.exporter.get_finished_spans()

    def test_parent_tree_current_ids_and_only_w3c_header(self):
        from opentelemetry import trace
        previous_provider = trace.get_tracer_provider()
        with self.handle.activate(), span("task.execute", kind="AGENT", attributes={"task_id": "task-1"}):
            parent_ids = current_ids()
            with span("gateway.request", kind="LLM") as child:
                ids = current_ids()
                child.set(model="assistant-local", input_tokens=3, output_tokens=2, total_tokens=5)
                child.set_status("completed")
                headers = inject_headers()
                self.assertEqual(set(headers), {"traceparent"})
                self.assertEqual(headers["traceparent"], f"00-{ids['trace_id']}-{ids['span_id']}-01")
            self.assertEqual(current_ids(), parent_ids)
        self.assertEqual(current_ids(), {})
        child, parent = self.finished()
        self.assertEqual(child.parent.span_id, parent.context.span_id)
        self.assertEqual(child.context.trace_id, parent.context.trace_id)
        self.assertIs(trace.get_tracer_provider(), previous_provider)
        self.assertEqual(child.attributes["llm.token_count.total"], 5)

    def test_event_log_and_provider_header_share_ids_then_reset(self):
        from assistant_lab.events import EventLog
        from assistant_lab.providers import LocalChatModel
        model = LocalChatModel("http://127.0.0.1:8888/v1", "unused", "SECRET_KEY")
        with TemporaryDirectory() as folder, patch.object(model._opener, "open") as opening:
            opening.return_value.__enter__.return_value.read.return_value = b'{"data":[]}'
            path = Path(folder) / "events.jsonl"
            log = EventLog(path, secrets=("SECRET_KEY",))
            with self.handle.activate(), span("gateway.request", kind="LLM"):
                ids = current_ids()
                log.emit("model_requested", request_id="request-1")
                model.list_models()
                request = opening.call_args.args[0]
                self.assertEqual(request.get_header("Traceparent"),
                                 f"00-{ids['trace_id']}-{ids['span_id']}-01")
            log.emit("model_requested", request_id="request-2")
            first, second = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(first["trace_id"], ids["trace_id"])
            self.assertEqual(first["span_id"], ids["span_id"])
            self.assertNotIn("trace_id", second)
            self.assertNotIn("span_id", second)
            self.assertNotIn("SECRET_KEY", path.read_text())

    def test_errors_never_capture_raw_exception_or_events(self):
        from opentelemetry.trace import StatusCode
        with self.handle.activate():
            with self.assertRaisesRegex(RuntimeError, "PRIVATE_EXCEPTION"):
                with span("tool.execute", kind="TOOL"):
                    raise RuntimeError("PRIVATE_EXCEPTION secret=SECRET_KEY")
        result = self.finished()[0]
        self.assertEqual(result.status.status_code, StatusCode.ERROR)
        self.assertEqual(result.events, ())
        self.assertIsNone(result.status.description)
        self.assertNotIn("PRIVATE_EXCEPTION", _otlp_request(self.finished()).decode("utf-8", errors="ignore"))

    def test_metadata_whitelist_redaction_and_status_separation(self):
        from opentelemetry.trace import StatusCode
        with self.handle.activate(), span("gateway.request", kind="LLM") as current:
            current.set(task_id="run-SECRET_KEY", model="assistant-local", input_tokens=3,
                        prompt="PRIVATE_PROMPT", command="rm -rf /", inputs="PRIVATE_INPUT",
                        count=True, total_tokens=-1, duration_ms=float("nan"), status="response_received",
                        steps=2, tool_calls=1)
            set_current_attributes(request_id="request-1", usage_known=True)
            self.assertEqual(current._native.status.status_code, StatusCode.UNSET)
            current.set_status("completed")
        attrs = dict(self.finished()[0].attributes)
        self.assertEqual(attrs["assistant.task_id"], "run-REDACTED")
        self.assertEqual(attrs["assistant.request_id"], "request-1")
        self.assertEqual(attrs["assistant.status"], "response_received")
        self.assertEqual(attrs["assistant.steps"], 2)
        self.assertEqual(attrs["assistant.tool_calls"], 1)
        self.assertFalse(any(key in attrs for key in ("assistant.prompt", "assistant.command", "assistant.inputs",
                                                      "assistant.count", "assistant.total_tokens", "assistant.duration_ms")))

    def test_disabled_activation_cannot_inject_or_mutate_outer_span(self):
        with self.handle.activate(), span("task.execute"):
            with TracingHandle().activate(), span("tool.execute"):
                self.assertEqual(current_ids(), {})
                self.assertEqual(inject_headers(), {})
                set_current_attributes(model="do-not-record")
        self.assertEqual(len(self.finished()), 1)
        self.assertNotIn("assistant.model", self.finished()[0].attributes)

    def test_unknown_names_and_kinds_cannot_become_payload(self):
        with self.handle.activate(), span("PRIVATE_PROMPT user code", kind="PRIVATE_INPUT"):
            pass
        self.assertEqual(self.finished()[0].name, "operation")
        self.assertEqual(self.finished()[0].attributes["openinference.span.kind"], "CHAIN")

    def test_embedding_counts_do_not_duplicate_llm_token_totals(self):
        with self.handle.activate(), span("gateway.request", kind="EMBEDDING") as item:
            item.set(model="assistant-embedding", total_tokens=8, input_tokens=8)
        attrs = self.finished()[0].attributes
        self.assertEqual(attrs["assistant.total_tokens"], 8)
        self.assertEqual(attrs["embedding.model_name"], "assistant-embedding")
        self.assertNotIn("llm.token_count.total", attrs)

    def test_final_wire_whitelist_rejects_native_attribute_injection(self):
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
        from opentelemetry.trace import Status, StatusCode
        with self.handle.activate(), span("gateway.request", kind="LLM") as item:
            item.set(model="assistant-local", total_tokens=4)
            native = item._native
            native.set_attribute("assistant.secret", "PRIVATE_SECRET")
            native.set_attribute("assistant.command", "PRIVATE_COMMAND")
            native.set_attribute("assistant.task_id", "task-SECRET_KEY")
            native.set_attribute("input.value", "PRIVATE_INPUT")
            native.set_attribute("llm.token_count.total", 9999)
            native.add_event("PRIVATE_EVENT", {"exception.message": "PRIVATE_EXCEPTION"})
            native.set_status(Status(StatusCode.ERROR, "PRIVATE_DESCRIPTION"))
        payload = _otlp_request(self.finished(), secrets=("SECRET_KEY",))
        for text in (b"PRIVATE_SECRET", b"PRIVATE_COMMAND", b"PRIVATE_INPUT", b"PRIVATE_EVENT",
                     b"PRIVATE_EXCEPTION", b"PRIVATE_DESCRIPTION", b"SECRET_KEY"):
            self.assertNotIn(text, payload)
        decoded = ExportTraceServiceRequest.FromString(payload)
        target = decoded.resource_spans[0].scope_spans[0].spans[0]
        attrs = {item.key: item.value for item in target.attributes}
        self.assertEqual(attrs["llm.token_count.total"].int_value, 4)
        self.assertEqual(attrs["assistant.task_id"].string_value, "task-REDACTED")
        self.assertEqual(len(target.events), 0)
        self.assertEqual(target.status.message, "")


@unittest.skipUnless(_SDK, "Install optional tracing dependencies")
class TelemetryTransportTests(unittest.TestCase):
    def setUp(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.server.get_requests.append(self.path)
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_POST(self):
                self.server.received.append(self.rfile.read(int(self.headers["Content-Length"])))
                self.send_response(self.server.code)
                if self.server.code == 302:
                    self.send_header("Location", self.server.location)
                self.send_header("Content-Length", str(len(self.server.body)))
                self.end_headers()
                self.wfile.write(self.server.body)
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.server.received, self.server.code, self.server.body = [], 200, b""
        self.server.get_requests = []
        self.server.location = f"http://127.0.0.1:{self.server.server_port}/redirected"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self.stop)
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1/traces"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def test_export_is_direct_protobuf_and_proxy_environment_is_ignored(self):
        from opentelemetry.sdk.trace.export import SpanExportResult
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
        with patch.dict(os.environ, {"HTTP_PROXY": "http://127.0.0.1:1", "HTTPS_PROXY": "http://127.0.0.1:1", "NO_PROXY": ""}):
            exporter = SafeOTLPExporter(self.url)
            result = exporter.export([])
        self.assertEqual(result, SpanExportResult.SUCCESS)
        self.assertEqual(len(self.server.received), 1)
        self.assertEqual(len(ExportTraceServiceRequest.FromString(self.server.received[0]).resource_spans), 0)

    def test_redirect_and_error_body_are_suppressed_without_retry(self):
        from opentelemetry.sdk.trace.export import SpanExportResult
        for code in (302, 500):
            self.server.code = code
            self.server.body = b"PRIVATE_BODY containing API_KEY"
            exporter = SafeOTLPExporter(self.url)
            output = io.StringIO()
            with redirect_stderr(output):
                self.assertEqual(exporter.export([]), SpanExportResult.FAILURE)
            self.assertEqual(exporter.failures, 1)
            self.assertEqual(output.getvalue(), "")
        self.assertEqual(len(self.server.received), 2)
        self.assertEqual(self.server.get_requests, [])

    def test_partial_rejection_and_oversized_response_fail_without_body_output(self):
        from opentelemetry.sdk.trace.export import SpanExportResult
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
        rejected = ExportTraceServiceResponse()
        rejected.partial_success.rejected_spans = 1
        rejected.partial_success.error_message = "PRIVATE_BODY"
        for body in (rejected.SerializeToString(), b"x" * 65_537):
            self.server.body = body
            exporter = SafeOTLPExporter(self.url)
            output = io.StringIO()
            with redirect_stderr(output):
                self.assertEqual(exporter.export([]), SpanExportResult.FAILURE)
            self.assertEqual(output.getvalue(), "")
            self.assertEqual(exporter.failures, 1)

    def test_configure_reuses_private_provider_and_flushes_to_collector(self):
        values = {"ASSISTANT_TRACING_ENABLED": "true", "ASSISTANT_OTLP_ENDPOINT": self.url,
                  "ASSISTANT_TRACE_PROJECT": "test-project", "ASSISTANT_API_KEY": "SECRET_KEY"}
        handle = configure_tracing(values)
        self.addCleanup(handle.shutdown)
        self.assertIs(handle, configure_tracing(values))
        with handle.activate(), span("task.execute", kind="AGENT") as item:
            item.set(task_id="task-1")
            item.set_status("completed")
        self.assertTrue(handle.force_flush())
        self.assertEqual(len(self.server.received), 1)
        self.assertEqual(handle.export_failures, 0)
        self.assertNotIn(b"SECRET_KEY", self.server.received[0])


if __name__ == "__main__":
    unittest.main()
