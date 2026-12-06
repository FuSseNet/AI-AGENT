"""Worker composition checks; all external services and model replies are fakes."""
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from assistant_lab.events import EventLog
from assistant_lab.gateway import TaskBudget
from assistant_lab.runtime import RuntimeConfig, TaskExecutor


def definition(name):
    return {"type": "function", "function": {"name": name,
            "parameters": {"type": "object", "properties": {}}}}


class RuntimeWebSearchTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.values = {"ASSISTANT_API_KEY": "gateway-private-key",
                       "ASSISTANT_DATABASE_URL": "private-dsn",
                       "ASSISTANT_WEB_SEARCH_PROVIDER": "searxng",
                       "ASSISTANT_WEB_SEARCH_URL": "http://127.0.0.1:8088"}
        self.config = RuntimeConfig(self.root, self.values)
        self.store = Mock()
        self.gateway = Mock()
        self.gateway.max_tokens = 1024
        self.gateway.budget = TaskBudget()
        self.web = Mock()
        self.web.definitions = [definition("web_search")]
        self.web.execute.return_value = {"ok": True, "results": [
            {"title": "Python docs", "url": "https://docs.python.org/3/",
             "snippet": "Found source fixture."}]}
        self.messages, self.catalogs = [], []

    def task(self, metadata=None):
        return SimpleNamespace(id="task", run_id="run", owner_id="owner", conversation_id="chat",
                               metadata=metadata or {}, goal="Найди документацию Python.")

    def scripted_search(self, messages, tools):
        self.messages.append(deepcopy(messages))
        self.catalogs.append(deepcopy(tools))
        if len(self.messages) == 1:
            return {"role": "assistant", "content": None, "tool_calls": [
                {"id": "search-1", "type": "function", "function": {
                    "name": "web_search", "arguments": json.dumps({"query": "Python docs"})}}]}
        return {"role": "assistant", "content": "Документация: https://docs.python.org/3/"}

    def run_search(self, task):
        self.gateway.complete.side_effect = self.scripted_search
        with patch.object(RuntimeConfig, "gateway", return_value=self.gateway), \
             patch("assistant_lab.web_search.load_web_search_tools", return_value=self.web) as loader:
            result = TaskExecutor(self.config, self.store)._execute(task, [])
        loader.assert_called_once_with(self.values, budget=self.gateway.budget)
        return result

    def test_chat_search_is_advertised_executed_and_journaled_without_payload_logs(self):
        with patch("assistant_lab.runtime.EventLog", wraps=EventLog) as log_factory:
            result = self.run_search(self.task())
        self.assertEqual(result.status, "completed")
        self.assertIn("web_search", [item["function"]["name"] for item in self.catalogs[0]])
        self.assertIn("create_reminder", [item["function"]["name"] for item in self.catalogs[0]])
        self.web.execute.assert_called_once_with("web_search", {"query": "Python docs"})
        self.store.begin_operation.assert_called_once_with("owner", "task", "run", "web_search",
                                                         {"argument_count": 1})
        self.assertEqual(self.store.finish_operation.call_args.args[2], "completed")
        self.assertIn("gateway-private-key", log_factory.call_args.kwargs["secrets"])
        tool_message = self.messages[1][-1]
        self.assertEqual(tool_message["role"], "tool")
        self.assertIn("Found source fixture.", tool_message["content"])
        log = (self.root / "runs/tasks/task/events.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("Python docs", log)
        self.assertNotIn("Found source fixture.", log)
        self.assertNotIn("gateway-private-key", log)

    def test_disabled_search_is_not_advertised(self):
        self.values["ASSISTANT_WEB_SEARCH_PROVIDER"] = "disabled"
        self.gateway.complete.return_value = {"role": "assistant", "content": "Готово."}
        with patch.object(RuntimeConfig, "gateway", return_value=self.gateway):
            result = TaskExecutor(self.config, self.store)._execute(self.task(), [])
        self.assertEqual(result.status, "completed")
        catalog = self.gateway.complete.call_args.args[1]
        self.assertNotIn("web_search", [item["function"]["name"] for item in catalog])
        self.store.begin_operation.assert_not_called()

    def test_sandbox_keeps_local_tools_and_composes_search_outside_docker(self):
        local = Mock()
        local.definitions = [definition("read_file")]
        with patch("assistant_lab.sandbox.SnapshotManager") as manager_class, \
             patch("assistant_lab.sandbox.DockerSandbox") as docker_class, \
             patch("assistant_lab.sandbox_tools.SandboxToolSet", return_value=local), \
             patch("assistant_lab.instructions.resolve_instructions", return_value=""):
            manager_class.return_value.load.return_value = SimpleNamespace(work=self.root)
            result = self.run_search(self.task({"kind": "sandbox", "snapshot_id": "snapshot"}))
        self.assertEqual(result.status, "completed")
        self.assertEqual({item["function"]["name"] for item in self.catalogs[0]},
                         {"read_file", "intime_group_schedule", "intime_lookup", "intime_schedule", "web_search"})
        local.execute.assert_not_called()
        self.web.execute.assert_called_once()
        docker_class.assert_called_once_with(manager_class.return_value, "snapshot", inputs=None)


if __name__ == "__main__":
    unittest.main()
