"""Optional, metadata-only OpenTelemetry with a local OTLP/protobuf boundary.

No auto-instrumentation, payload capture or global tracer-provider replacement.
Exporter failures are counted without logging HTTP bodies or exception details.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import math
import re
import threading
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .config import ConfigError


_NAMES = frozenset({"task.lifecycle", "task.execute", "agent.run", "agent.step", "planner.plan", "workflow.run",
                    "workflow.stage", "context.compaction", "memory.remember", "memory.recall",
                    "gateway.request", "tool.execute", "operation"})
_KINDS = frozenset({"AGENT", "CHAIN", "LLM", "TOOL", "RETRIEVER", "EMBEDDING"})
_STRINGS = frozenset({"task_id", "run_id", "task_kind", "stage", "skill", "tool", "model", "purpose",
                     "request_id", "status"})
_COUNTS = frozenset({"step", "steps", "tool_calls", "count", "planning_requests", "input_tokens", "output_tokens", "total_tokens",
                    "reserved_tokens"})
_BOOLEANS = frozenset({"ok", "usage_known"})
_SAFE_TEXT = re.compile(r"[A-Za-z0-9_.:/@+\-]{1,256}\Z")
_PROJECT = re.compile(r"[A-Za-z0-9_.\-]{1,64}\Z")
_ACTIVE: ContextVar[TracingHandle | None] = ContextVar("assistant_tracing", default=None)
_CURRENT: ContextVar[SafeSpan | None] = ContextVar("assistant_span", default=None)
_LOCK = threading.Lock()
_HANDLES: dict[tuple, TracingHandle] = {}
_DEFAULT = None


def _enabled(value) -> bool:
    if type(value) is bool:
        return value
    if isinstance(value, str) and value.strip().lower() in {"true", "false"}:
        return value.strip().lower() == "true"
    raise ConfigError("ASSISTANT_TRACING_ENABLED должен быть true или false.")


def _endpoint(value: str) -> str:
    try:
        p = urlsplit(value)
        if (p.scheme not in {"http", "https"} or p.hostname not in {"127.0.0.1", "localhost", "::1"}
                or p.username is not None or p.password is not None or p.path != "/v1/traces"
                or p.query or p.fragment or p.port == 0 or any(c in value for c in "\r\n\x00 ")):
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise ConfigError("OTLP endpoint должен быть локальным адресом /v1/traces без ключей и параметров.") from None
    return value


def _secrets(values: dict) -> tuple[str, ...]:
    return tuple(sorted({v for k, v in values.items() if isinstance(k, str) and isinstance(v, str) and v
                         and any(part in k for part in ("KEY", "PASSWORD", "SECRET", "TOKEN", "DATABASE_URL", "DSN"))},
                        key=len, reverse=True))


def _attributes(values: dict, secrets: tuple[str, ...]) -> dict:
    clean = {}
    if not isinstance(values, dict):
        return clean
    for key, value in values.items():
        if key in _STRINGS and isinstance(value, str) and _SAFE_TEXT.fullmatch(value):
            for secret in secrets:
                value = value.replace(secret, "REDACTED")
            clean["assistant." + key] = value
        elif key in _COUNTS and type(value) is int and 0 <= value <= 2**63 - 1:
            clean["assistant." + key] = value
        elif key in _BOOLEANS and type(value) is bool:
            clean["assistant." + key] = value
        elif key == "duration_ms" and type(value) in (int, float):
            try:
                if math.isfinite(value) and 0 <= value <= 2**63 - 1:
                    clean["assistant.duration_ms"] = value
            except OverflowError:
                pass
    return clean


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _otlp_request(spans, secrets=()):
    # Public protocol messages avoid the stock requests exporter's redirects,
    # environment proxy handling, retries and raw response-body log messages.
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest
    request = ExportTraceServiceRequest()
    for source in spans:
        resource = request.resource_spans.add()
        for key in ("service.name", "openinference.project.name"):
            value = source.resource.attributes.get(key)
            if isinstance(value, str):
                attr = resource.resource.attributes.add(key=key)
                for secret in secrets:
                    value = value.replace(secret, "REDACTED")
                attr.value.string_value = value
        scope = resource.scope_spans.add()
        scope.scope.name = "assistant_lab"
        target = scope.spans.add(name=source.name if source.name in _NAMES else "operation")
        target.trace_id = source.context.trace_id.to_bytes(16, "big")
        target.span_id = source.context.span_id.to_bytes(8, "big")
        target.flags = int(source.context.trace_flags)
        if source.parent:
            target.parent_span_id = source.parent.span_id.to_bytes(8, "big")
        target.kind = source.kind.value + 1
        target.start_time_unix_nano = source.start_time
        target.end_time_unix_nano = source.end_time
        target.status.code = source.status.status_code.value
        # Deliberately omit status descriptions, events, links and exception data.
        kind = source.attributes.get("openinference.span.kind", "CHAIN")
        kind = kind if isinstance(kind, str) and kind in _KINDS else "CHAIN"
        attrs = _attributes({key.removeprefix("assistant."): value for key, value in source.attributes.items()
                             if key.startswith("assistant.")}, secrets)
        attrs["openinference.span.kind"] = kind
        if "assistant.model" in attrs:
            if kind == "LLM":
                attrs["llm.model_name"] = attrs["assistant.model"]
            elif kind == "EMBEDDING":
                attrs["embedding.model_name"] = attrs["assistant.model"]
        if kind == "LLM":
            for name, suffix in (("input_tokens", "prompt"), ("output_tokens", "completion"), ("total_tokens", "total")):
                if "assistant." + name in attrs:
                    attrs["llm.token_count." + suffix] = attrs["assistant." + name]
        for key, value in attrs.items():
            item = target.attributes.add(key=key)
            if type(value) is bool:
                item.value.bool_value = value
            elif type(value) is int:
                item.value.int_value = value
            elif type(value) is float:
                item.value.double_value = value
            elif isinstance(value, str):
                item.value.string_value = value
    return request.SerializeToString()


class SafeOTLPExporter:
    """SDK exporter interface; bounded local transport, no diagnostics payloads."""
    def __init__(self, endpoint: str, *, timeout: float = 3, secrets=()):
        self.endpoint, self.timeout = _endpoint(endpoint), timeout
        self.secrets = secrets
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())
        self.failures = 0
        self._lock = threading.Lock()

    def export(self, spans):
        from opentelemetry.sdk.trace.export import SpanExportResult
        try:
            payload = _otlp_request(spans, self.secrets)
            if len(payload) > 1_048_576:
                raise ValueError()
            req = Request(self.endpoint, data=payload, headers={"Content-Type": "application/x-protobuf",
                          "Accept": "application/x-protobuf", "User-Agent": "assistant-lab-otel/0.1"})
            with self._opener.open(req, timeout=self.timeout) as response:
                if response.status != 200:
                    raise ValueError()
                raw = response.read(65_537)
            if len(raw) > 65_536:
                raise ValueError()
            from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceResponse
            answer = ExportTraceServiceResponse.FromString(raw)
            if answer.partial_success.rejected_spans:
                raise ValueError()
            return SpanExportResult.SUCCESS
        except Exception as error:
            if isinstance(error, HTTPError):
                error.close()
            with self._lock:
                self.failures += 1
            return SpanExportResult.FAILURE

    def shutdown(self):
        pass

    def force_flush(self, timeout_millis=30000):
        return self.failures == 0


class SafeSpan:
    def __init__(self, native=None, *, kind="CHAIN", secrets=()):
        self._native, self._kind, self._secrets = native, kind, secrets

    def set(self, attributes=None, **values):
        if self._native is None:
            return self
        clean = _attributes({**(attributes if isinstance(attributes, dict) else {}), **values}, self._secrets)
        for key, value in clean.items():
            self._native.set_attribute(key, value)
        if "assistant.model" in clean:
            if self._kind == "LLM":
                self._native.set_attribute("llm.model_name", clean["assistant.model"])
            elif self._kind == "EMBEDDING":
                self._native.set_attribute("embedding.model_name", clean["assistant.model"])
        if self._kind == "LLM":
            for source, target in (("input_tokens", "prompt"), ("output_tokens", "completion"), ("total_tokens", "total")):
                if "assistant." + source in clean:
                    self._native.set_attribute("llm.token_count." + target, clean["assistant." + source])
        return self

    def set_status(self, status: str):
        if self._native is not None:
            from opentelemetry.trace import Status, StatusCode
            code = StatusCode.UNSET
            if isinstance(status, str):
                if status in {"failed", "error", "interrupted", "canceled", "limit_reached", "unknown"}:
                    code = StatusCode.ERROR
                elif status in {"completed", "ok", "response_received", "waiting_input", "waiting_approval", "skipped", "idle"}:
                    code = StatusCode.OK
            self._native.set_status(Status(code))
        return self


class TracingHandle:
    def __init__(self, provider=None, *, secrets=(), exporter=None):
        self.provider, self.exporter, self.secrets = provider, exporter, secrets
        self.enabled = provider is not None
        self.closed = False
        self.tracer = provider.get_tracer("assistant_lab") if provider is not None else None

    @contextmanager
    def activate(self):
        token = _ACTIVE.set(self)
        try:
            yield self
        finally:
            _ACTIVE.reset(token)

    def force_flush(self, timeout_millis: int = 5000) -> bool:
        if not self.enabled or self.closed:
            return True
        return bool(self.provider.force_flush(timeout_millis=timeout_millis)) and not self.export_failures

    @property
    def export_failures(self) -> int:
        return getattr(self.exporter, "failures", 0)

    def shutdown(self):
        if not self.closed:
            if self.provider is not None:
                self.provider.shutdown()
            self.closed = True


def configure_tracing(values: dict) -> TracingHandle:
    """Create/reuse a private SDK provider; never replace the global provider."""
    global _DEFAULT
    if not _enabled(values.get("ASSISTANT_TRACING_ENABLED", "false")):
        handle = TracingHandle()
        _DEFAULT = handle
        return handle
    endpoint = _endpoint(values.get("ASSISTANT_OTLP_ENDPOINT", ""))
    project = values.get("ASSISTANT_TRACE_PROJECT", "assistant-lab")
    if not isinstance(project, str) or not _PROJECT.fullmatch(project):
        raise ConfigError("Название проекта трассировки: 1–64 латинских буквы, цифры, '.', '_' или '-'.")
    secrets = _secrets(values)
    key = endpoint, project, secrets
    with _LOCK:
        if key not in _HANDLES or _HANDLES[key].closed:
            try:
                from opentelemetry.sdk.resources import Resource
                from opentelemetry.sdk.trace import TracerProvider
                from opentelemetry.sdk.trace.export import BatchSpanProcessor
                from opentelemetry.sdk.trace.sampling import ALWAYS_ON
                import opentelemetry.proto.collector.trace.v1.trace_service_pb2
            except ImportError:
                raise ConfigError("Для трассировки установи optional dependency tracing: pip install -e '.[tracing]'.") from None
            provider = TracerProvider(resource=Resource({"service.name": "assistant-lab",
                                                        "openinference.project.name": project}),
                                      sampler=ALWAYS_ON, shutdown_on_exit=True)
            exporter = SafeOTLPExporter(endpoint, secrets=secrets)
            provider.add_span_processor(BatchSpanProcessor(exporter, max_queue_size=2048,
                max_export_batch_size=128, schedule_delay_millis=1000, export_timeout_millis=5000))
            _HANDLES[key] = TracingHandle(provider, secrets=secrets, exporter=exporter)
        handle = _HANDLES[key]
    _DEFAULT = handle
    return handle


@contextmanager
def span(name: str, *, kind: str = "CHAIN", attributes: dict | None = None):
    handle = _ACTIVE.get() or _DEFAULT
    if handle is None or not handle.enabled or handle.closed:
        yield SafeSpan()
        return
    kind = kind if isinstance(kind, str) and kind in _KINDS else "CHAIN"
    name = name if isinstance(name, str) and name in _NAMES else "operation"
    from opentelemetry.trace import SpanKind
    # The SDK context manager must never record arbitrary exception data.
    native_kind = SpanKind.CLIENT if kind in {"LLM", "EMBEDDING"} else SpanKind.INTERNAL
    with handle.tracer.start_as_current_span(name, kind=native_kind,
            record_exception=False, set_status_on_exception=False) as native:
        native.set_attribute("openinference.span.kind", kind)
        safe = SafeSpan(native, kind=kind, secrets=handle.secrets)
        safe.set(attributes)
        token = _CURRENT.set(safe)
        try:
            yield safe
        except BaseException:
            safe.set_status("failed")
            raise
        finally:
            _CURRENT.reset(token)


def set_current_attributes(**attributes):
    handle = _ACTIVE.get() or _DEFAULT
    if handle is None or not handle.enabled or handle.closed:
        return
    current = _CURRENT.get()
    if current is not None:
        current.set(**attributes)


def current_ids() -> dict[str, str]:
    handle = _ACTIVE.get() or _DEFAULT
    if handle is None or not handle.enabled or handle.closed:
        return {}
    current = _CURRENT.get()
    if current is None or current._native is None:
        return {}
    context = current._native.get_span_context()
    return {"trace_id": f"{context.trace_id:032x}", "span_id": f"{context.span_id:016x}"} if context.is_valid else {}


def inject_headers() -> dict[str, str]:
    current = _CURRENT.get()
    identifiers = current_ids()
    if not identifiers:
        return {}
    flags = int(current._native.get_span_context().trace_flags) & 1
    return {"traceparent": f"00-{identifiers['trace_id']}-{identifiers['span_id']}-{flags:02x}"}
