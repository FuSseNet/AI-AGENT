"""One model boundary for generation, planning, compaction and embeddings.

The operator configures a local LiteLLM endpoint or the OpenRouter API.
A task owns one budget shared by every stage and model purpose.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import math
import re
import threading
from time import monotonic
from typing import Callable
from uuid import uuid4

from .config import ConfigError
from .providers import LocalChatModel, ModelError
from .telemetry import span, set_current_attributes
from .task_control import checkpoint


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int
    output_tokens: int
    total_tokens: int

    @classmethod
    def parse(cls, raw: object) -> TokenUsage | None:
        if raw is None:
            return None
        if not isinstance(raw, dict):
            raise ModelError("Шлюз вернул некорректный usage.")
        a = raw.get("prompt_tokens", raw.get("input_tokens"))
        b = raw.get("completion_tokens", raw.get("output_tokens", 0))
        total = raw.get("total_tokens")
        if any(type(n) is not int or n < 0 for n in (a, b, total)) or total != a + b:
            raise ModelError("Шлюз вернул некорректный usage.")
        return cls(a, b, total)


@dataclass(frozen=True)
class ModelResult:
    message: dict
    usage: TokenUsage | None
    model: str
    request_id: str
    finish_reason: str
    duration_ms: int


class BudgetExceeded(ModelError):
    pass


class TaskBudget:
    """Reserve conservative token estimates BEFORE calls; failures stay charged.

    This is a per-process, per-task guard, not a replacement for persisted
    owner budgets in LiteLLM. Missing usage is unknown, never a zero charge.
    """
    def __init__(self, max_requests: int = 50, max_tokens: int = 1_000_000,
                 timeout_seconds: int = 1800):
        if any(type(n) is not int or n < 1 for n in (max_requests, max_tokens, timeout_seconds)):
            raise ValueError("Лимиты бюджета должны быть положительными целыми числами.")
        self.max_requests, self.max_tokens = max_requests, max_tokens
        self.deadline = monotonic() + timeout_seconds
        self.requests = self.charged_tokens = self.known_tokens = self.unknown_requests = 0
        self._lock = threading.Lock()

    def reserve(self, tokens: int) -> None:
        if type(tokens) is not int or tokens < 1:
            raise ValueError("Резерв должен быть положительным целым числом.")
        with self._lock:
            if (monotonic() >= self.deadline or self.requests >= self.max_requests
                    or self.charged_tokens + tokens > self.max_tokens):
                raise BudgetExceeded("Исчерпан общий бюджет задачи (время, запросы или токены).")
            self.requests += 1
            self.charged_tokens += tokens

    def remaining_seconds(self) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise BudgetExceeded("Исчерпано время задачи.")
        return remaining

    def restore_usage(self, records: list[dict]) -> None:
        """Carry persisted request charges into a fresh continuation attempt."""
        if not isinstance(records, list):
            raise ModelError("Недопустимый сохранённый учёт задачи.")
        requests = charged = known = unknown = 0
        for record in records:
            if not isinstance(record, dict) or type(record.get("usage_known")) is not bool:
                raise ModelError("Недопустимый сохранённый учёт задачи.")
            reservation, total = record.get("reserved_tokens"), record.get("total_tokens")
            if type(reservation) is not int or reservation < 1:
                raise ModelError("Недопустимый сохранённый учёт задачи.")
            if record["usage_known"]:
                if type(total) is not int or total < 0:
                    raise ModelError("Недопустимый сохранённый учёт задачи.")
                known += total
                charged += total
            else:
                unknown += 1
                charged += reservation
            requests += 1
        with self._lock:
            if self.requests or self.charged_tokens or self.known_tokens or self.unknown_requests:
                raise ModelError("Учёт можно восстановить только в новом бюджете попытки.")
            self.requests, self.charged_tokens = requests, charged
            self.known_tokens, self.unknown_requests = known, unknown

    def settle(self, reservation: int, usage: TokenUsage | None) -> None:
        with self._lock:
            if usage is None:
                self.unknown_requests += 1
            else:
                self.charged_tokens += usage.total_tokens - reservation
                self.known_tokens += usage.total_tokens


def estimate_tokens(value: object) -> int:
    """UTF-8 byte upper estimate plus chat framing reserve, not measured usage."""
    data = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    return len(data.encode("utf-8")) + 1024


class GatewayClient(LocalChatModel):
    def __init__(self, base_url: str, model: str, api_key: str,
                 timeout: int = 60, max_tokens: int = 2048, *,
                 budget: TaskBudget | None = None, task_id: str | None = None,
                 recorder: Callable[[dict], None] | None = None):
        if not api_key or any(c in api_key for c in "\r\n"):
            raise ConfigError("Укажите ASSISTANT_API_KEY для выбранного API.")
        super().__init__(base_url, model, api_key, timeout, max_tokens, allow_openrouter=True)
        if self.openrouter and not re.fullmatch(r"[\w-]+/[\w-][\w.:-]*", model, re.ASCII):
            raise ConfigError("Для OpenRouter укажите точный ASSISTANT_MODEL в формате провайдер/модель.")
        self.budget = budget or TaskBudget()
        self.task_id = task_id or uuid4().hex
        self.recorder = recorder
        self.last_result: ModelResult | None = None

    def list_models(self) -> list[str]:
        if not self.openrouter:
            return super().list_models()
        data = self._request(f"/models/{self.model}/endpoints").get("data")
        if not isinstance(data, dict) or not isinstance(data.get("endpoints"), list):
            raise ModelError("OpenRouter не вернул список маршрутов для выбранной модели.")
        return [self.model] if data["endpoints"] else []

    def _invoke(self, endpoint: str, payload: dict, purpose: str, reserve: int) -> tuple[dict, str, int]:
        checkpoint()
        self.budget.reserve(reserve)
        request_id = uuid4().hex
        set_current_attributes(request_id=request_id)
        payload = dict(payload)
        if not self.openrouter:
            payload["metadata"] = {"task_id": self.task_id, "purpose": purpose, "request_id": request_id}
        start = monotonic()
        usage = None
        status = "failed"
        previous_timeout = self.timeout
        try:
            self.timeout = min(previous_timeout, self.budget.remaining_seconds())
            data = self._request(endpoint, payload)
            usage = TokenUsage.parse(data.get("usage"))
            status = "response_received"
            result = data, request_id, round((monotonic() - start) * 1000)
        finally:
            self.timeout = previous_timeout
            self.budget.settle(reserve, usage)
            record = {"task_id": self.task_id, "request_id": request_id,
                      "model": payload["model"], "purpose": purpose, "status": status,
                      "duration_ms": round((monotonic() - start) * 1000),
                      "input_tokens": usage.input_tokens if usage else None,
                      "output_tokens": usage.output_tokens if usage else None,
                      "total_tokens": usage.total_tokens if usage else None,
                      "reserved_tokens": reserve, "usage_known": usage is not None}
            set_current_attributes(**record)
            if self.recorder:
                # Accounting must fail closed; never continue with an unrecorded call.
                try:
                    self.recorder(record)
                except Exception:
                    raise ModelError("Не удалось сохранить учёт запроса шлюза.") from None
            # A canceled synchronous HTTP call may still finish at the provider.
            # Settle/persist usage even on HTTP failure before honoring the stop.
            checkpoint()
        return result

    def complete_result(self, messages: list[dict], tools: list[dict], *,
                        purpose: str = "generation", max_tokens: int | None = None) -> ModelResult:
        with span("gateway.request", kind="LLM", attributes={
                "model": self.model, "purpose": purpose, "task_id": self.task_id}) as trace:
            result = self._complete_result(messages, tools, purpose=purpose, max_tokens=max_tokens)
            trace.set_status("completed")
            return result

    def _complete_result(self, messages: list[dict], tools: list[dict], *,
                         purpose: str = "generation", max_tokens: int | None = None) -> ModelResult:
        output_limit = self.max_tokens if max_tokens is None else max_tokens
        if type(output_limit) is not int or not 1 <= output_limit <= 16384:
            raise ModelError("Некорректный резерв ответа модели.")
        payload = {"model": self.model, "messages": messages, "max_tokens": output_limit, "stream": False}
        if tools:
            payload.update(tools=tools, tool_choice="auto")
            if self.openrouter:
                payload["provider"] = {"require_parameters": True}
        data, identifier, duration = self._invoke(
            "/chat/completions", payload, purpose, estimate_tokens({"messages": messages, "tools": tools}) + output_limit)
        choices = data.get("choices")
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ModelError("Шлюз не вернул choices[0].")
        choice = choices[0]
        reason = choice.get("finish_reason", "stop")
        if reason in {"length", "content_filter"}:
            raise ModelError("Генерация прервана; задача не считается завершённой.")
        raw = choice.get("message")
        if not isinstance(raw, dict) or raw.get("role") != "assistant":
            raise ModelError("Шлюз не вернул сообщение assistant.")
        message = {"role": "assistant", "content": raw.get("content")}
        if raw.get("tool_calls") is not None:
            message["tool_calls"] = raw["tool_calls"]
        result = ModelResult(message, TokenUsage.parse(data.get("usage")),
                             data.get("model") if isinstance(data.get("model"), str) else self.model,
                             identifier, str(reason), duration)
        self.last_result = result
        return result

    def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        # Compatibility port for the existing native agent and planner.
        return self.complete_result(messages, tools).message

    def embed(self, texts: list[str], *, model: str, truncate: bool | None = None) -> list[list[float]]:
        with span("gateway.request", kind="EMBEDDING", attributes={
                "model": model, "purpose": "embedding", "task_id": self.task_id}) as trace:
            vectors = self._embed(texts, model=model, truncate=truncate)
            trace.set(count=len(vectors))
            trace.set_status("completed")
            return vectors

    def _embed(self, texts: list[str], *, model: str, truncate: bool | None = None) -> list[list[float]]:
        if (not model or not isinstance(texts, list) or not 1 <= len(texts) <= 64
                or any(not isinstance(s, str) or not s.strip() or len(s.encode("utf-8")) > 65536 for s in texts)):
            raise ModelError("Для embeddings нужны модель и непустые ограниченные тексты.")
        if truncate is not None and type(truncate) is not bool:
            raise ModelError("truncate должен быть boolean.")
        payload = {"model": model, "input": texts, "encoding_format": "float"}
        if truncate is not None:
            payload["truncate"] = truncate
        data, _, _ = self._invoke("/embeddings", payload, "embedding", estimate_tokens(texts))
        rows = data.get("data")
        if not isinstance(rows, list) or len(rows) != len(texts):
            raise ModelError("Шлюз вернул неверное число эмбеддингов.")
        values = {}
        for row in rows:
            if not isinstance(row, dict) or type(row.get("index")) is not int or row["index"] in values:
                raise ModelError("Шлюз вернул некорректные индексы embeddings.")
            vector = row.get("embedding")
            if (not isinstance(vector, list) or not 1 <= len(vector) <= 16384
                    or any(type(n) not in (int, float) or not math.isfinite(n) for n in vector)
                    or not any(vector)):
                raise ModelError("Шлюз вернул некорректный вектор.")
            values[row["index"]] = [float(n) for n in vector]
        if set(values) != set(range(len(texts))) or len({len(v) for v in values.values()}) != 1:
            raise ModelError("Шлюз вернул несовместимые embeddings.")
        return [values[i] for i in range(len(texts))]


class GatewayEmbedder:
    def __init__(self, gateway: GatewayClient, model: str, *, profile: str = "raw",
                 input_type: str = "document"):
        if profile not in {"raw", "embeddinggemma2"} or input_type not in {"document", "query"}:
            raise ConfigError("Неизвестный профиль или тип входа embeddings.")
        self.gateway, self.model, self.profile, self.input_type = gateway, model, profile, input_type

    def embed(self, texts: list[str]) -> list[list[float]]:
        if self.profile == "raw":
            return self.gateway.embed(texts, model=self.model)
        if (not isinstance(texts, list) or not texts
                or any(not isinstance(text, str) or not text.strip() for text in texts)):
            raise ModelError("Для памяти нужен непустой текст.")
        prefix = "task: search result | query: " if self.input_type == "query" else "title: none | text: "
        inputs = [prefix + text for text in texts]
        # Model's architectural limit; Studio may have a lower physical batch.
        # Backend must reject it explicitly, never silently clip the note.
        if any(len(text.encode("utf-8")) > 8192 - 64 for text in inputs):
            raise ModelError("Текст слишком длинный для embedding-профиля; разбей заметку на части.")
        vectors = self.gateway.embed(inputs, model=self.model, truncate=False)
        if any(len(vector) != 768 for vector in vectors):
            raise ModelError("EmbeddingGemma 2 должна вернуть 768 координат; проверь модель и проекцию.")
        return vectors


class PurposeChatModel:
    """Share gateway/budget while labeling a planner's model calls."""
    def __init__(self, gateway: GatewayClient, purpose: str, context_manager=None):
        self.gateway, self.purpose, self.context_manager = gateway, purpose, context_manager

    def complete(self, messages: list[dict], tools: list[dict]) -> dict:
        prepared = self.context_manager.prepare(messages, tools) if self.context_manager else messages
        return self.gateway.complete_result(prepared, tools, purpose=self.purpose).message
