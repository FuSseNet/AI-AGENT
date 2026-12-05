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
