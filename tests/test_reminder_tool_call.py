"""Run a scripted model turn through the worker and a disposable PostgreSQL DB."""
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from assistant_lab.gateway import TaskBudget
from assistant_lab.runtime import RuntimeConfig, TaskExecutor
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"), "Requires disposable PostgreSQL")
class ReminderToolCallTests(unittest.TestCase):
    def test_list_then_cancel_selected_series(self):
        from assistant_lab.reminders import ReminderTools, schedule

        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = "reminder-test-" + str(uuid4())
        self.addCleanup(self.clean, store, owner)
        service = AssistantService(store)
        cid = service.new_conversation(owner).id
        other = service.new_conversation(owner).id
        when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        series = schedule(store, owner, cid, when, "Зарядка", "daily")
        hidden = schedule(store, owner, other, when, "Другое")
        tools = ReminderTools(store, owner, cid)
        self.assertFalse(tools.execute("cancel_reminder", {"reminder_id": hidden["reminder_id"]})["ok"])

        def call(name, args):
            return {"role": "assistant", "tool_calls": [{"id": "call", "type": "function",
                    "function": {"name": name, "arguments": json.dumps(args)}}]}

        gateway = Mock(max_tokens=1024, budget=TaskBudget())
        def scripted(messages, definitions):
            results = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
            if results:
                receipt = results[-1]
                self.assertTrue(receipt["ok"])
                if "reminders" in receipt:
                    item, = receipt["reminders"]
                    self.assertEqual((item["text"], item["repeat"]), ("Зарядка", "daily"))
                    return {"role": "assistant", "content": "1. Зарядка · каждый день · " + item["reminder_id"]}
                return {"role": "assistant", "content": "Серия отменена."}
            previous = [m["content"] for m in messages if m["role"] == "assistant"]
            if previous:
                return call("cancel_reminder", {"reminder_id": previous[-1].split()[-1]})
            return call("list_reminders", {})

        gateway.complete.side_effect = scripted
        with TemporaryDirectory() as root, patch.object(RuntimeConfig, "gateway", return_value=gateway):
            cfg = RuntimeConfig(Path(root), {"ASSISTANT_API_KEY": "unused", "ASSISTANT_DATABASE_URL": "unused"})
            for goal in ("Какие у меня напоминания?", "Отмени первую серию"):
                service.submit(owner, cid, goal)
                result = service.tick(TaskExecutor(cfg, store), owner)
                self.assertEqual(result.status, "completed")
                self.assertEqual(result.result["tool_calls"], 1)
        self.assertEqual(tools.execute("list_reminders", {}), {"ok": True, "reminders": []})
        self.assertFalse(tools.execute("cancel_reminder", {"reminder_id": series["reminder_id"]})["ok"])
        self.assertEqual(ReminderTools(store, owner, other).execute("list_reminders", {})["reminders"][0]["reminder_id"],
                         hidden["reminder_id"])

    def test_scripted_chat_creates_one_reminder(self):
        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = "reminder-test-" + str(uuid4())
        self.addCleanup(self.clean, store, owner)
        service = AssistantService(store)
        cid = service.new_conversation(owner).id
        when = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=1)
        args = {"when": when.isoformat(), "text": "Взять документы"}
        service.submit(owner, cid, f"Напомни {args['when']} взять документы")
        gateway = Mock(max_tokens=1024, budget=TaskBudget())
        gateway.complete.side_effect = [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call_reminder", "type": "function", "function": {
                    "name": "create_reminder", "arguments": json.dumps(args)}}]},
            {"role": "assistant", "content": "Напоминание сохранено."},
        ]
        with TemporaryDirectory() as root, patch.object(RuntimeConfig, "gateway", return_value=gateway):
            cfg = RuntimeConfig(Path(root), {"ASSISTANT_API_KEY": "unused", "ASSISTANT_DATABASE_URL": "unused"})
            result = service.tick(TaskExecutor(cfg, store), owner)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.result["tool_calls"], 1)
        first, second = gateway.complete.call_args_list
        self.assertIn("create_reminder", [t["function"]["name"] for t in first.args[1]])
        reply, = [message for message in second.args[0] if message["role"] == "tool"]
        self.assertEqual(reply["tool_call_id"], "call_reminder")
        receipt = json.loads(reply["content"])
        self.assertTrue(receipt["ok"])
        self.assertEqual(receipt["delivery_status"], "awaiting_telegram_link")
        self.assertTrue(receipt["delivery_requires_running_channel"])
        with store.connection() as conn:
            rows = conn.execute("""SELECT id::text, conversation_id::text, due_at, body
                FROM assistant_lab.reminders WHERE owner_id=%s""", (owner,)).fetchall()
        self.assertEqual(rows, [{"id": receipt["reminder_id"], "conversation_id": cid,
                                 "due_at": when, "body": args["text"]}])

    @staticmethod
    def clean(store, owner):
        with store.connection() as conn:
            for table in ("operations", "messages", "runs", "tasks", "conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (owner,))
