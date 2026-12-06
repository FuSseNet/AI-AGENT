from copy import deepcopy
import json
from types import SimpleNamespace
import unittest

from assistant_lab.context import ContextError, ContextManager, estimate_context_tokens
from assistant_lab.providers import ModelError


def assistant(text):
    return {"role": "assistant", "content": text}


def user(text):
    return {"role": "user", "content": text}


def tool_batch(identifier, text):
    return [{"role": "assistant", "content": None, "tool_calls": [
        {"id": identifier, "type": "function", "function": {"name": "read_file", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": identifier, "content": text}]


class Gateway:
    def __init__(self, response="Прочитан файл; изменение пока не выполнялось."):
        self.response, self.requests = response, []

    def complete_result(self, messages, tools, **kwargs):
        self.requests.append((deepcopy(messages), deepcopy(tools), kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return SimpleNamespace(message=assistant(self.response))


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.system = {"role": "system", "content": "Системные правила сохраняются дословно."}

    def test_small_input_copied_without_gateway_request(self):
        gateway = Gateway()
        source = [self.system, user("Привет")]
        result = ContextManager(gateway).prepare(source, [])
        self.assertEqual(source, result)
        self.assertIsNot(source, result)
        result[0]["content"] = "changed"
        self.assertNotEqual(source, result)
        self.assertFalse(gateway.requests)

    def test_old_turn_compacted_latest_user_and_system_preserved(self):
        gateway = Gateway()
        source = [self.system, user("Предыдущее поручение"), assistant("x" * 2600), user("Новое поручение")]
        before = deepcopy(source)
        manager = ContextManager(gateway, context_tokens=3000, reply_tokens=1500)
        result = manager.prepare(source, [])
        self.assertEqual(before, source)
        self.assertEqual(result[0], self.system)
        self.assertEqual(result[-1], source[-1])
        self.assertEqual(result[1]["role"], "user")
        self.assertIn("недоверенные данные", result[1]["content"])
        self.assertEqual(len(result), 3)
        self.assertEqual(gateway.requests[0][2], {"purpose": "compaction", "max_tokens": 512})

    def test_compaction_never_splits_tool_call_result(self):
        gateway = Gateway()
        old = tool_batch("old", "x" * 2200)
        recent = tool_batch("recent", "current result")
        source = [self.system, user("Цель владельца"), *old, *recent]
        manager = ContextManager(gateway, context_tokens=2600, reply_tokens=1000)
        result = manager.prepare(source, [])
        self.assertEqual(result[-2:], recent)
        self.assertEqual(result[2], source[1])
        data = json.loads(gateway.requests[0][0][1]["content"])
        self.assertEqual(data["journal"], old)
        self.assertNotIn("recent", data["previous_summary"])

    def test_pending_batch_is_kept_with_completed_results(self):
        gateway = Gateway()
        old = tool_batch("old", "x" * 2200)
        pending = tool_batch("pending", "ignored")[0]
        source = [self.system, user("Цель"), *old, pending]
        result = ContextManager(gateway, context_tokens=2600, reply_tokens=1000).prepare(source, [])
        self.assertEqual(result[-1], pending)

    def test_parallel_tool_batch_must_have_every_result(self):
        first = tool_batch("one", "one")[0]
        first["tool_calls"].append(tool_batch("two", "two")[0]["tool_calls"][0])
        source = [self.system, user("goal"), first,
                  {"role": "tool", "tool_call_id": "two", "content": "2"},
                  {"role": "tool", "tool_call_id": "one", "content": "1"}]
        self.assertEqual(ContextManager(Gateway()).prepare(source, []), source)
        source[-1]["tool_call_id"] = "two"
        with self.assertRaises(ContextError):
            ContextManager(Gateway()).prepare(source, [])

    def test_orphan_tool_fails_even_if_input_fits(self):
        with self.assertRaises(ContextError):
            ContextManager(Gateway()).prepare([self.system, user("goal"),
                {"role": "tool", "tool_call_id": "lost", "content": "secret"}], [])

    def test_malformed_tool_identifier_safe_error(self):
        source = [self.system, user("goal"), *tool_batch("one", "data")]
        source[-1]["tool_call_id"] = {"bad": "id"}
        with self.assertRaises(ContextError):
            ContextManager(Gateway()).prepare(source, [])

    def test_oversized_current_instruction_not_silently_truncated(self):
        gateway = Gateway()
        with self.assertRaises(ContextError):
            ContextManager(gateway, context_tokens=1024, reply_tokens=128).prepare(
                [self.system, user("z" * 5000)], [])
        self.assertFalse(gateway.requests)

    def test_oversized_indivisible_tool_result_not_sent_to_compactor(self):
        gateway = Gateway()
        source = [self.system, user("goal"), *tool_batch("old", "z" * 8000), *tool_batch("new", "small")]
        with self.assertRaises(ContextError):
            ContextManager(gateway, context_tokens=2600, reply_tokens=1000).prepare(source, [])
        self.assertFalse(gateway.requests)

    def test_tool_schemas_count_toward_context(self):
        tools = [{"description": "x" * 12000}]
        with self.assertRaises(ContextError):
            ContextManager(Gateway(), context_tokens=2600, reply_tokens=1000).prepare(
                [self.system, user("goal")], tools)

    def test_compaction_gateway_failure_safe_and_no_fallback(self):
        gateway = Gateway(ModelError("sensitive backend details"))
        source = [self.system, user("old"), assistant("x" * 2600), user("new")]
        with self.assertRaises(ContextError) as error:
            ContextManager(gateway, context_tokens=3000, reply_tokens=1500).prepare(source, [])
        self.assertNotIn("sensitive", str(error.exception))
        self.assertEqual(len(gateway.requests), 1)

    def test_empty_or_oversized_summary_rejected(self):
        source = [self.system, user("old"), assistant("x" * 2600), user("new")]
        for response in ("", "x" * 4097):
            with self.subTest(response_length=len(response)), self.assertRaises(ContextError):
                ContextManager(Gateway(response), context_tokens=3000, reply_tokens=1500).prepare(source, [])

    def test_custom_model_token_counter_used(self):
        calls = []
        def counter(messages, tools):
            calls.append((messages, tools))
            return 500
        ContextManager(Gateway(), context_tokens=1024, reply_tokens=128, counter=counter).prepare(
            [self.system, user("x" * 10000)], [])
        self.assertEqual(len(calls), 1)

    def test_invalid_counter_rejected(self):
        with self.assertRaises(ContextError):
            ContextManager(Gateway(), counter=lambda m, t: True).prepare([self.system, user("goal")], [])

    def test_estimate_counts_unicode_bytes_and_framing(self):
        english = estimate_context_tokens([user("a" * 100)], [])
        russian = estimate_context_tokens([user("я" * 100)], [])
        self.assertGreater(russian, english)
        self.assertGreater(english, 50)

    def test_bundled_skill_schemas_leave_space_for_first_kibibyte(self):
        # A context guard must not make an ordinary small-project review fail
        # before useful reading. Keep this tied to shipped prompts/schemas.
        from pathlib import Path
        import tempfile
        from assistant_lab.events import EventLog
        from assistant_lab.skill_tools import SkillToolSet
        from assistant_lab.skills import SkillRegistry, DEFAULT_SKILLS_DIR
        from assistant_lab.task_queue import TaskQueue
        from assistant_lab.task_tools import TaskTools
        from assistant_lab.tools import FileTools
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            registry = SkillRegistry(DEFAULT_SKILLS_DIR)
            for meta in registry.list_skills():
                with self.subTest(skill=meta.name):
                    files = FileTools(root, root / "report.md", project_mode=True)
                    tools = SkillToolSet(files, registry, EventLog(root / "events.jsonl"),
                                         selected_name=meta.name, task_tools=TaskTools(TaskQueue(root), root))
                    self.assertLessEqual(len(tools.system_prompt.encode("utf-8")), 5 * 1024)
                    source = [{"role": "system", "content": tools.system_prompt},
                              user("Выполни скилл для названных материалов."),
                              *tool_batch("read", "x" * 1024)]
                    gateway = Gateway()
                    ContextManager(gateway, 8192, 2048).prepare(source, tools.definitions)
                    self.assertFalse(gateway.requests)


if __name__ == "__main__":
    unittest.main()
