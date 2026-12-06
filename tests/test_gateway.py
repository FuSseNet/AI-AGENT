from copy import deepcopy
from io import BytesIO
import json
import unittest
from unittest.mock import patch

from assistant_lab.config import ConfigError
from assistant_lab.gateway import BudgetExceeded, GatewayClient, GatewayEmbedder, TaskBudget, TokenUsage
from assistant_lab.providers import LocalChatModel, ModelError


MESSAGES = [{"role": "system", "content": "rules"}, {"role": "user", "content": "hello"}]


def chat(usage=None, message=None, reason="stop"):
    result = {"choices": [{"finish_reason": reason,
        "message": message or {"role": "assistant", "content": "answer"}}], "model": "served-model"}
    if usage is not None:
        result["usage"] = usage
    return result


def usage(prompt=10, completion=2):
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def vectors(values=None):
    return {"data": values if values is not None else [{"index": 0, "embedding": [1, 0]}],
            "usage": {"prompt_tokens": 3, "total_tokens": 3}}


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.records = []
        self.client = GatewayClient("http://127.0.0.1:4000/v1", "assistant-local", "private-scoped-key",
                                    max_tokens=64, task_id="task-id", recorder=self.records.append)

    def test_scoped_key_required(self):
        for key in ("", "key\nheader"):
            with self.subTest(key=repr(key)), self.assertRaises(ConfigError):
                GatewayClient("http://127.0.0.1:4000/v1", "model", key)

    def test_openrouter_sends_https_with_native_tools_and_no_internal_metadata(self):
        client = GatewayClient("https://openrouter.ai/api/v1/", "example/model:free", "test-key")
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": "probe", "arguments": "{}"}}]}
        response = chat(usage(), message, "tool_calls")
        tools = [{"type": "function", "function": {"name": "probe"}}]
        with patch.object(client._opener, "open", return_value=BytesIO(json.dumps(response).encode())) as send:
            self.assertEqual(client.complete(MESSAGES, tools), message)
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "https://openrouter.ai/api/v1/chat/completions")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(request.get_header("Authorization"), "Bearer test-key")
        payload = json.loads(request.data)
        self.assertEqual(payload["tools"], tools)
        self.assertEqual(payload["provider"], {"require_parameters": True})
        self.assertNotIn("metadata", payload)
        with patch.object(client, "_request", return_value={"data": {"endpoints": [{}]}}) as get:
            self.assertEqual(client.list_models(), ["example/model:free"])
            get.assert_called_once_with("/models/example/model:free/endpoints")
        with self.assertRaises(ConfigError):
            GatewayClient("https://openrouter.ai.example.com/api/v1", "example/model", "test-key")

    def test_native_tool_calls_preserved_without_flattening(self):
        message = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "call-1", "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]}
        tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
        source = deepcopy(MESSAGES)
        with patch.object(self.client, "_request", return_value=chat(usage(), message, "tool_calls")) as request:
            result = self.client.complete_result(MESSAGES, tools)
        self.assertEqual(result.message, message)
        self.assertEqual(result.model, "served-model")
        self.assertEqual(result.usage, TokenUsage(10, 2, 12))
        self.assertEqual(source, MESSAGES)
        payload = request.call_args.args[1]
        self.assertEqual(payload["tools"], tools)
        self.assertEqual(payload["tool_choice"], "auto")

    def test_payload_metadata_has_request_task_purpose_but_no_key(self):
        with patch.object(self.client, "_request", return_value=chat(usage())) as request:
            result = self.client.complete_result(MESSAGES, [], purpose="planning")
        endpoint, payload = request.call_args.args
        self.assertEqual(endpoint, "/chat/completions")
        self.assertEqual(payload["metadata"], {"task_id": "task-id", "purpose": "planning",
                                             "request_id": result.request_id})
        self.assertNotIn("private-scoped-key", json.dumps(payload))
        self.assertNotIn("private-scoped-key", json.dumps(self.records))
        self.assertNotIn("tools", payload)
        self.assertNotIn("tool_choice", payload)
        self.assertEqual(self.records[0]["request_id"], result.request_id)

    def test_known_usage_replaces_reservation(self):
        with patch.object(self.client, "_request", return_value=chat(usage(70, 5))):
            self.client.complete(MESSAGES, [])
        self.assertEqual(self.client.budget.requests, 1)
        self.assertEqual(self.client.budget.charged_tokens, 75)
        self.assertEqual(self.client.budget.known_tokens, 75)
        self.assertEqual(self.client.budget.unknown_requests, 0)
        self.assertTrue(self.records[0]["usage_known"])

    def test_unknown_usage_keeps_conservative_reservation_not_zero(self):
        with patch.object(self.client, "_request", return_value=chat()):
            self.client.complete(MESSAGES, [])
        record = self.records[0]
        self.assertFalse(record["usage_known"])
        self.assertIsNone(record["total_tokens"])
        self.assertEqual(self.client.budget.charged_tokens, record["reserved_tokens"])
        self.assertGreater(self.client.budget.charged_tokens, 64)
        self.assertEqual(self.client.budget.unknown_requests, 1)

    def test_transport_failure_charged_as_unknown_and_recorded_failed(self):
        with patch.object(self.client, "_request", side_effect=ModelError("safe transport error")):
            with self.assertRaises(ModelError):
                self.client.complete(MESSAGES, [])
        self.assertEqual(self.records[0]["status"], "failed")
        self.assertFalse(self.records[0]["usage_known"])
        self.assertEqual(self.client.budget.unknown_requests, 1)
        self.assertGreater(self.client.budget.charged_tokens, 0)

    def test_invalid_usage_does_not_zero_charge(self):
        with patch.object(self.client, "_request", return_value=chat({"prompt_tokens": 5,
                "completion_tokens": 2, "total_tokens": 0})):
            with self.assertRaises(ModelError):
                self.client.complete(MESSAGES, [])
        self.assertEqual(self.records[0]["status"], "failed")
        self.assertIsNone(self.records[0]["total_tokens"])
        self.assertGreater(self.client.budget.charged_tokens, 0)

    def test_request_limit_blocks_before_network_and_does_not_record_fake_call(self):
        self.client.budget = TaskBudget(max_requests=1)
        with patch.object(self.client, "_request", return_value=chat(usage())) as request:
            self.client.complete(MESSAGES, [])
            with self.assertRaises(BudgetExceeded):
                self.client.complete(MESSAGES, [])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(len(self.records), 1)

    def test_token_reservation_limit_blocks_before_network(self):
        self.client.budget = TaskBudget(max_tokens=10)
        with patch.object(self.client, "_request") as request:
            with self.assertRaises(BudgetExceeded):
                self.client.complete(MESSAGES, [])
        request.assert_not_called()
        self.assertEqual(self.client.budget.requests, 0)

    def test_actual_usage_exceeding_limit_blocks_next_call(self):
        self.client.budget = TaskBudget(max_tokens=2000)
        with patch.object(self.client, "_request", return_value=chat(usage(2500, 10))) as request:
            self.client.complete(MESSAGES, [])
            with self.assertRaises(BudgetExceeded):
                self.client.complete(MESSAGES, [])
        self.assertEqual(request.call_count, 1)
        self.assertEqual(self.client.budget.charged_tokens, 2510)

    def test_expired_deadline_blocks_before_network(self):
        self.client.budget.deadline = 0
        with patch.object(self.client, "_request") as request:
            with self.assertRaises(BudgetExceeded):
                self.client.complete(MESSAGES, [])
        request.assert_not_called()

    def test_deadline_clamps_transport_timeout_and_restores_it(self):
        observed = []
        def respond(endpoint, payload):
            observed.append(self.client.timeout)
            return chat(usage())
        previous = self.client.timeout
        with patch.object(self.client.budget, "remaining_seconds", return_value=0.25), \
                patch.object(self.client, "_request", side_effect=respond):
            self.client.complete(MESSAGES, [])
        self.assertEqual(observed, [0.25])
        self.assertEqual(self.client.timeout, previous)

    def test_invalid_budget_reservations_cannot_increase_remaining_budget(self):
        budget = TaskBudget()
        for value in (0, -1, True, 1.5):
            with self.subTest(value=value), self.assertRaises(ValueError):
                budget.reserve(value)
        self.assertEqual((budget.requests, budget.charged_tokens), (0, 0))

    def test_generation_compaction_embeddings_share_one_budget(self):
        self.client.budget = TaskBudget(max_requests=3)
        responses = [chat(usage(10, 1)), chat(usage(20, 2)), vectors()]
        with patch.object(self.client, "_request", side_effect=responses) as request:
            self.client.complete(MESSAGES, [])
            self.client.complete_result(MESSAGES, [], purpose="compaction", max_tokens=32)
            GatewayEmbedder(self.client, "embedding-local").embed(["note"])
            with self.assertRaises(BudgetExceeded):
                self.client.complete(MESSAGES, [])
        self.assertEqual(request.call_count, 3)
        self.assertEqual(self.client.budget.known_tokens, 36)
        self.assertEqual([r["purpose"] for r in self.records], ["generation", "compaction", "embedding"])
        self.assertEqual({r["task_id"] for r in self.records}, {"task-id"})

    def test_embeddings_reordered_by_server_indices(self):
        rows = [{"index": 1, "embedding": [0, 2]}, {"index": 0, "embedding": [3, 0]}]
        with patch.object(self.client, "_request", return_value=vectors(rows)) as request:
            actual = self.client.embed(["one", "two"], model="embedding-local")
        self.assertEqual(actual, [[3.0, 0.0], [0.0, 2.0]])
        endpoint, payload = request.call_args.args
        self.assertEqual(endpoint, "/embeddings")
        self.assertEqual(payload["model"], "embedding-local")
        self.assertEqual(payload["input"], ["one", "two"])

    def test_embeddinggemma_prefixes_dimension_and_explicit_no_truncation(self):
        document = GatewayEmbedder(self.client, "embedding-local", profile="embeddinggemma2")
        query = GatewayEmbedder(self.client, "embedding-local", profile="embeddinggemma2", input_type="query")
        response = vectors([{"index": 0, "embedding": [1.0] * 768}])
        with patch.object(self.client, "_request", return_value=response) as request:
            document.embed(["note"])
            query.embed(["question"])
        first, second = [call.args[1] for call in request.call_args_list]
        self.assertEqual(first["input"], ["title: none | text: note"])
        self.assertEqual(second["input"], ["task: search result | query: question"])
        self.assertIs(first["truncate"], False)
        self.assertEqual(first["encoding_format"], "float")
        with patch.object(self.client, "_request", return_value=vectors()):
            with self.assertRaises(ModelError):
                document.embed(["note"])
        with patch.object(self.client, "_request") as request:
            with self.assertRaises(ModelError):
                document.embed(["x" * 8192])
        request.assert_not_called()

    def test_duplicate_missing_invalid_embedding_indices_rejected(self):
        cases = [[{"index": 0, "embedding": [1]}, {"index": 0, "embedding": [2]}],
                 [{"index": 0, "embedding": [1]}, {"index": 3, "embedding": [2]}],
                 [{"index": False, "embedding": [1]}, {"index": 1, "embedding": [2]}],
                 [{"index": 0, "embedding": [1]}]]
        for rows in cases:
            with self.subTest(rows=rows), patch.object(self.client, "_request", return_value=vectors(rows)):
                with self.assertRaises(ModelError):
                    self.client.embed(["one", "two"], model="embedding-local")

    def test_nonfinite_zero_empty_and_inconsistent_vectors_rejected(self):
        for vector in ([float("nan")], [float("inf")], [True], [], [0, 0], ["1"]):
            with self.subTest(vector=vector), patch.object(self.client, "_request",
                    return_value=vectors([{"index": 0, "embedding": vector}])):
                with self.assertRaises(ModelError):
                    self.client.embed(["one"], model="embedding-local")
        rows = [{"index": 0, "embedding": [1]}, {"index": 1, "embedding": [1, 2]}]
        with patch.object(self.client, "_request", return_value=vectors(rows)):
            with self.assertRaises(ModelError):
                self.client.embed(["one", "two"], model="embedding-local")

    def test_invalid_embedding_input_rejected_before_network(self):
        with patch.object(self.client, "_request") as request:
            for texts in ([], [""], [" "], ["x" * 65537], ["a"] * 65, [3]):
                with self.subTest(texts_length=len(texts)), self.assertRaises(ModelError):
                    self.client.embed(texts, model="embedding-local")
            with self.assertRaises(ModelError):
                self.client.embed(["one"], model="")
        request.assert_not_called()

    def test_recorder_failure_fails_closed_after_charging_usage(self):
        self.client.recorder = lambda record: (_ for _ in ()).throw(RuntimeError("secret db detail"))
        with patch.object(self.client, "_request", return_value=chat(usage())):
            with self.assertRaises(ModelError) as error:
                self.client.complete(MESSAGES, [])
        self.assertNotIn("secret db detail", str(error.exception))
        self.assertEqual(self.client.budget.charged_tokens, 12)

    def test_direct_provider_generation_disabled_and_no_fallback(self):
        provider = LocalChatModel("http://127.0.0.1:8888/v1", "backend")
        with patch.object(provider, "_request") as direct:
            with self.assertRaises(ModelError):
                provider.complete(MESSAGES, [])
        direct.assert_not_called()
        with patch.object(self.client, "_request", side_effect=ModelError("gateway unavailable")) as gateway:
            with self.assertRaises(ModelError):
                self.client.complete(MESSAGES, [])
        self.assertEqual(gateway.call_count, 1)

    def test_truncated_result_never_returns_completed_text(self):
        for reason in ("length", "content_filter"):
            with self.subTest(reason=reason), patch.object(self.client, "_request",
                    return_value=chat(usage(), reason=reason)):
                with self.assertRaises(ModelError):
                    self.client.complete(MESSAGES, [])

    def test_token_usage_zero_is_measured_but_missing_is_unknown(self):
        self.assertEqual(TokenUsage.parse(usage(0, 0)), TokenUsage(0, 0, 0))
        self.assertIsNone(TokenUsage.parse(None))
        for raw in ({}, {"prompt_tokens": True, "completion_tokens": 0, "total_tokens": 1},
                    {"prompt_tokens": -1, "completion_tokens": 1, "total_tokens": 0}):
            with self.subTest(raw=raw), self.assertRaises(ModelError):
                TokenUsage.parse(raw)


if __name__ == "__main__":
    unittest.main()
