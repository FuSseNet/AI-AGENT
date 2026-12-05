"""Channel-selected skills retain explicit project grants and read-only tools."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from assistant_lab.config import ConfigError
from assistant_lab.gateway import TaskBudget
from assistant_lab.runtime import RuntimeConfig, TaskExecutor
from assistant_lab.workflows import WorkflowError


class SkillTaskTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "project"
        self.project.mkdir()
        (self.project / "README.md").write_text("Fixture project.\n", encoding="utf-8")
        self.cfg = RuntimeConfig(self.root, {"ASSISTANT_API_KEY": "fixture-key",
            "ASSISTANT_DATABASE_URL": "fixture-dsn", "ASSISTANT_CONTEXT_TOKENS": "24000"})
        self.gateway = Mock()
        self.gateway.max_tokens, self.gateway.budget = 256, TaskBudget()
        self.executor = TaskExecutor(self.cfg, Mock())

    def task(self, metadata):
        return SimpleNamespace(id="task", run_id="run", owner_id="fixture-owner", metadata=metadata,
                               goal="/review Explain this project.")

    def test_missing_relative_and_missing_absolute_grants_fail_before_model(self):
        for granted in (None, "project", str(self.root / "absent")):
            with self.subTest(project=granted), patch.object(RuntimeConfig, "gateway", return_value=self.gateway):
                with self.assertRaises((ConfigError, WorkflowError)):
                    self.executor(self.task({"kind": "skill", "skill": "project-review", "project": granted}), [])
        self.gateway.complete.assert_not_called()

    def test_selected_skill_reads_only_selected_root_and_saves_report(self):
        replies = []
        for call, name, arguments in (
                ("list", "list_files", {}),
                ("read", "read_file", {"path": "README.md"}),
                ("save", "save_report", {"content": "Fixture project review."})):
            replies.append({"role": "assistant", "content": None, "tool_calls": [{"id": call,
                "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}]})
        replies.append({"role": "assistant", "content": "Report saved."})
        observed = []

        def respond(messages, tools):
            names = {tool["function"]["name"] for tool in tools}
            self.assertIn("read_file", names)
            self.assertIn("save_report", names)
            self.assertTrue(names.isdisjoint({"run_shell", "write_file", "patch_file", "remember_note"}))
            if messages[-1]["role"] == "tool":
                result = json.loads(messages[-1]["content"])
                self.assertTrue(result["ok"], result)
                observed.append(result)
            return replies.pop(0)

        self.gateway.complete.side_effect = respond
        with patch.object(RuntimeConfig, "gateway", return_value=self.gateway):
            result = self.executor(self.task({"kind": "skill", "skill": "project-review",
                                              "project": str(self.project)}), [])
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.result["tool_calls"], 3)
        self.assertIn("Fixture project.", observed[1]["content"])
        self.assertTrue(Path(result.result["report"]).is_file())
        self.assertEqual((self.project / "README.md").read_text(encoding="utf-8"), "Fixture project.\n")


if __name__ == "__main__":
    unittest.main()
