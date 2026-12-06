"""Mocked model/Calendar composition and unknown-write fencing."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from assistant_lab.agent import FatalToolError
from assistant_lab.calendar_tools import CalendarTools
from assistant_lab.gateway import TaskBudget
from assistant_lab.runtime import JournaledTools, RuntimeConfig, TaskExecutor


class RuntimeCalendarTests(unittest.TestCase):
    def test_chat_catalog_calls_owner_calendar_and_journals_no_payload(self):
        with TemporaryDirectory() as temporary:
            config = RuntimeConfig(Path(temporary), {"ASSISTANT_API_KEY": "gateway-private",
                "ASSISTANT_DATABASE_URL": "database-private", "ASSISTANT_GOOGLE_CALENDAR_ENABLED": "true"})
            store, gateway, calendar = Mock(), Mock(), Mock()
            calendar.definitions = CalendarTools(Mock(), task_id="task", run_id="run").definitions
            calendar.execute.return_value = {"ok": False, "error": "calendar_connection_required", "connection_required": True}
            gateway.max_tokens, gateway.budget = 1024, TaskBudget()
            gateway.complete.side_effect = [
                {"role": "assistant", "content": None, "tool_calls": [{"id": "calendar-1", "type": "function", "function": {
                    "name": "list_calendar_events", "arguments": json.dumps({"start": "2099-01-01T10:00", "end": "2099-01-01T12:00"})}}]},
                {"role": "assistant", "content": "Подключите Google Calendar через TUI."}]
            task = SimpleNamespace(id="task", run_id="run", owner_id="owner", conversation_id="conversation", metadata={}, goal="Посмотри календарь")
            with patch.object(RuntimeConfig, "gateway", return_value=gateway), \
                 patch("assistant_lab.calendar_tools.load_calendar_tools", return_value=calendar) as loader:
                result = TaskExecutor(config, store)._execute(task, [])
            self.assertEqual(result.status, "completed")
            loader.assert_called_once_with(config.root, config.values, store, "owner", task_id="task", run_id="run", budget=gateway.budget)
            names = {item["function"]["name"] for item in gateway.complete.call_args.args[1]}
            self.assertIn("create_calendar_event", names)
            self.assertIn("create_reminder", names)
            self.assertEqual(store.begin_operation.call_args.args[3], "list_calendar_events")
            log = (config.root / "runs/tasks/task/events.jsonl").read_text(encoding="utf-8")
            self.assertNotIn("2099", log)
            self.assertNotIn("database-private", log)

    def test_uncertain_calendar_write_stops_journal_without_replay(self):
        tools, store = Mock(), Mock()
        tools.execute.return_value = {"ok": False, "error": "calendar_write_unknown"}
        task = SimpleNamespace(owner_id="owner", id="task", run_id="run")
        wrapped = JournaledTools(tools, store, task, TaskBudget())
        with self.assertRaises(FatalToolError):
            wrapped.execute("create_calendar_event", {"title": "Private event"})
        self.assertEqual(tools.execute.call_count, 1)
        self.assertEqual(store.finish_operation.call_args.args[2], "unknown")


if __name__ == "__main__":
    unittest.main()
