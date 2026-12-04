from datetime import datetime, timezone
import json
import unittest
from unittest.mock import Mock

from assistant_lab.memory import MemoryHit, MemoryItem, MemoryUnavailable
from assistant_lab.memory_tools import MemoryTools


def item(text="Я предпочитаю короткие ответы", owner="owner-a", model="embed-v1", identifier="note-1"):
    return MemoryItem(identifier, owner, text, "owner-explicit", model, 768, datetime.now(timezone.utc))


class MemoryToolTests(unittest.TestCase):
    def setUp(self):
        self.memory = Mock()
        self.memory.model_id = "embed-v1"
        self.tools = MemoryTools(self.memory, "owner-a")

    def test_explicit_remember_binds_owner_and_source(self):
        self.memory.remember.return_value = item()
        result = self.tools.execute("remember_note", {"text": "Я предпочитаю короткие ответы"})
        self.assertTrue(result["ok"])
        self.memory.remember.assert_called_once_with("owner-a", "Я предпочитаю короткие ответы",
                                                     source="owner-explicit")
        self.assertEqual(result["memory_id"], "note-1")
        self.assertNotIn("embedding", result)
        self.assertNotIn("owner_id", result)

    def test_model_cannot_supply_owner_or_model_or_source(self):
        for arguments in ({"text": "note", "owner_id": "owner-b"},
                          {"text": "note", "model_id": "other"},
                          {"text": "note", "source": "forged"}):
            self.assertEqual(self.tools.execute("remember_note", arguments)["error"], "invalid_arguments")
        for arguments in ({"query": "note", "owner_id": "owner-b"},
                          {"query": "note", "model": "other"}):
            self.assertFalse(self.tools.execute("recall_notes", arguments)["ok"])
        self.memory.remember.assert_not_called()
        self.memory.recall.assert_not_called()

    def test_recall_returns_only_notes_from_bound_owner_and_model(self):
        self.memory.recall.return_value = [MemoryHit(item(), 0.81)]
        result = self.tools.execute("recall_notes", {"query": "Как отвечать?"})
        self.memory.recall.assert_called_once_with("owner-a", "Как отвечать?", limit=5)
        self.assertEqual(result["matches"], [{"memory_id": "note-1", "text": "Я предпочитаю короткие ответы",
                                              "source": "owner-explicit", "score": 0.81}])
        self.assertFalse(result["partial"])
        for foreign in [item(owner="owner-b", text="DO_NOT_DISCLOSE"),
                        item(model="other", text="DO_NOT_DISCLOSE")]:
            self.memory.recall.return_value = [MemoryHit(foreign, 1)]
            denied = self.tools.execute("recall_notes", {"query": "note"})
            self.assertFalse(denied["ok"])
            self.assertNotIn("DO_NOT_DISCLOSE", json.dumps(denied))

    def test_limits_validate_utf8_and_types_before_backend(self):
        cases = [("remember_note", {"text": "я" * 8193}),
                 ("remember_note", {"text": ""}),
                 ("recall_notes", {"query": "я" * 4097}),
                 ("recall_notes", {"query": "ok", "limit": True}),
                 ("recall_notes", {"query": "ok", "limit": 0}),
                 ("recall_notes", {"query": "ok", "limit": 11}),
                 ("recall_notes", {"query": "ok", "limit": 1.0}),
                 ("recall_notes", []), ("remember_note", {"text": "nul\x00text"})]
        for name, arguments in cases:
            with self.subTest(name=name, arguments_type=type(arguments).__name__):
                self.assertEqual(self.tools.execute(name, arguments)["error"], "invalid_arguments")
        self.memory.remember.assert_not_called()
        self.memory.recall.assert_not_called()

    def test_result_byte_bound_omits_whole_notes_and_marks_partial(self):
        text = "я" * 4000
        self.memory.recall.return_value = [MemoryHit(item(text, identifier=f"n-{i}"), .8) for i in range(3)]
        result = self.tools.execute("recall_notes", {"query": "notes", "limit": 3})
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 16384)
        self.assertTrue(result["partial"])
        self.assertEqual(result["omitted_count"], 1)
        self.assertEqual(len(result["matches"]), 2)
        self.assertTrue(all(row["text"] == text for row in result["matches"]))

    def test_single_oversized_result_is_not_silently_truncated(self):
        self.memory.recall.return_value = [MemoryHit(item("x" * 16384), .8)]
        result = self.tools.execute("recall_notes", {"query": "note"})
        self.assertEqual(result["matches"], [])
        self.assertTrue(result["partial"])
        self.assertEqual(result["omitted_count"], 1)

    def test_backend_failures_are_sanitized_and_write_is_uncertain(self):
        self.memory.remember.side_effect = RuntimeError("DATABASE_PASSWORD=SECRET")
        self.memory.recall.side_effect = RuntimeError("PROVIDER_TOKEN=SECRET")
        write = self.tools.execute("remember_note", {"text": "note"})
        read = self.tools.execute("recall_notes", {"query": "note"})
        self.assertEqual(write["error"], "memory_write_unknown")
        self.assertEqual(read["error"], "memory_unavailable")
        self.assertNotIn("SECRET", json.dumps([write, read]))
        self.assertEqual(self.memory.remember.call_count, 1)

    def test_embedding_failure_before_repository_does_not_claim_unknown_write(self):
        self.memory.remember.side_effect = MemoryUnavailable("PROVIDER_TOKEN=SECRET")
        result = self.tools.execute("remember_note", {"text": "note"})
        self.assertEqual(result["error"], "memory_unavailable")
        self.assertNotIn("SECRET", json.dumps(result))

    def test_invalid_backend_score_does_not_escape_as_json_nan(self):
        for score in (float("nan"), float("inf"), True):
            self.memory.recall.return_value = [MemoryHit(item(), score)]
            self.assertEqual(self.tools.execute("recall_notes", {"query": "q"})["error"], "memory_unavailable")

    def test_definitions_have_no_permissions_and_are_independent_copies(self):
        definitions = self.tools.definitions
        self.assertEqual({d["function"]["name"] for d in definitions}, {"remember_note", "recall_notes"})
        for definition in definitions:
            properties = definition["function"]["parameters"]["properties"]
            self.assertNotIn("owner_id", properties)
            self.assertNotIn("model", properties)
        definitions[0]["function"]["name"] = "forged"
        self.assertEqual(self.tools.definitions[0]["function"]["name"], "remember_note")
        self.assertEqual(self.tools.execute("forged", {})["error"], "unknown_tool")
        self.memory.remember.assert_not_called()
        self.memory.recall.assert_not_called()


if __name__ == "__main__":
    unittest.main()
