from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from assistant_lab.agent import AgentRunner
from assistant_lab.events import EventLog
from assistant_lab.gateway import TaskBudget
from assistant_lab.instruction_tools import InstructionTools
from assistant_lab.runtime import JournaledTools


class RuntimeBoundaries(unittest.TestCase):
    def task(self):
        return SimpleNamespace(owner_id="owner", id="task", run_id="run")

    def test_journal_loss_after_effect_stops_model_without_retry(self):
        store, tools, model = Mock(), Mock(), Mock()
        tools.definitions = [{"type": "function", "function": {"name": "effect"}}]
        tools.execute.return_value = {"ok": True}
        store.begin_operation.return_value = "op"
        store.finish_operation.side_effect = RuntimeError("DATABASE_SECRET")
        model.complete.return_value = {"role": "assistant", "content": None, "tool_calls": [
            {"id": "1", "type": "function", "function": {"name": "effect", "arguments": '{"PRIVATE":"secret"}'}}]}
        with TemporaryDirectory() as temp:
            log = EventLog(Path(temp) / "trace.jsonl")
            result = AgentRunner(model, JournaledTools(tools, store, self.task(), TaskBudget()), log).run("do it")
            self.assertEqual(result.status, "failed")
            self.assertNotIn("DATABASE_SECRET", result.final_text)
            self.assertNotIn("PRIVATE", (Path(temp) / "trace.jsonl").read_text())
        self.assertEqual(model.complete.call_count, 1)
        self.assertEqual(tools.execute.call_count, 1)
        self.assertEqual(store.begin_operation.call_args.args[-1], {"argument_count": 1})

    def test_missing_intent_record_prevents_effect(self):
        store, tools = Mock(), Mock()
        store.begin_operation.side_effect = RuntimeError("connection lost")
        from assistant_lab.agent import FatalToolError
        with self.assertRaises(FatalToolError):
            JournaledTools(tools, store, self.task(), TaskBudget()).execute("effect", {})
        tools.execute.assert_not_called()

    def test_unknown_effect_exception_is_fatal(self):
        from assistant_lab.agent import FatalToolError
        store, tools = Mock(), Mock()
        tools.execute.side_effect = RuntimeError("unknown external effect")
        with self.assertRaises(FatalToolError):
            JournaledTools(tools, store, self.task(), TaskBudget()).execute("effect", {})
        self.assertEqual(store.finish_operation.call_args.args[2], "unknown")

    def test_transport_timeout_or_incomplete_write_cannot_be_retried_by_model(self):
        from assistant_lab.agent import FatalToolError
        for name, result in [("run_shell", {"ok": False, "timed_out": True}),
                             ("run_shell", {"ok": False, "canceled": True}),
                             ("run_shell", {"ok": False, "output_limited": True}),
                             ("mcp_remote_write", {"ok": False, "error": "mcp_failed"}),
                             ("remember_note", {"ok": False, "error": "memory_write_unknown"}),
                             ("write_file", {"ok": False, "error": "invalid_container_response"})]:
            with self.subTest(name=name, result=result):
                store, tools = Mock(), Mock()
                tools.execute.return_value = result
                with self.assertRaises(FatalToolError):
                    JournaledTools(tools, store, self.task(), TaskBudget()).execute(name, {})
                self.assertEqual(store.finish_operation.call_args.args[2], "unknown")

    def test_dashboard_escapes_data_and_keeps_unknown_usage_visible(self):
        from assistant_lab.dashboard import render_dashboard
        html = render_dashboard([{"id": "<script>alert(1)</script>", "status": "failed", "requests": 2,
                                 "measured_tokens": 9, "unknown_requests": 1,
                                 "unknown_reserve": 800, "duration_ms": 20}])
        self.assertNotIn("<script>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("800", html)
        self.assertIn("запросов с неизвестным usage", html)

    def test_scoped_rules_are_seen_before_edit_and_outside_scope_is_rejected(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "src").mkdir()
            (root / "AGENTS.md").write_text("Root rules", encoding="utf-8")
            (root / "src" / "AGENTS.md").write_text("Local rules", encoding="utf-8")
            tools = Mock()
            tools.execute.return_value = {"ok": True, "content": "file"}
            scoped = InstructionTools(tools, root)
            denied = scoped.execute("write_file", {"path": "src/new.py"})
            self.assertFalse(denied["ok"])
            self.assertIn("Local rules", denied["instructions"])
            tools.execute.assert_not_called()
            self.assertTrue(scoped.execute("write_file", {"path": "src/new.py"})["ok"])
            read = scoped.execute("read_file", {"path": "src/file.py"})
            self.assertIn("Local rules", read["workspace_instructions"])
            self.assertFalse(scoped.execute("read_file", {"path": "../secret"})["ok"])


if __name__ == "__main__":
    unittest.main()
