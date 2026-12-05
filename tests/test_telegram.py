"""Telegram channel contract and disposable PostgreSQL round trip without LLM."""
import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

from assistant_lab.channels.telegram.channel import issue_link, receive
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore

HAS_CLIENT = importlib.util.find_spec("aiogram") is not None


@unittest.skipUnless(HAS_CLIENT, "Install telegram extra")
class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_secret_and_ack(self):
        from aiohttp.test_utils import TestClient, TestServer
        from assistant_lab.channels.telegram.__main__ import webhook_app
        store = Mock()
        async with TestClient(TestServer(webhook_app(store, "owner", 2, "secret"))) as client:
            with patch("assistant_lab.channels.telegram.__main__.receive") as handler:
                denied = await client.post("/telegram/webhook", json={"update_id": 1})
                self.assertEqual(denied.status, 403)
                handler.assert_not_called()
                headers = {"X-Telegram-Bot-Api-Secret-Token": "secret"}
                ok = await client.post("/telegram/webhook", headers=headers, json={"update_id": 1})
                self.assertEqual(ok.status, 200)
                handler.assert_called_once_with(store, "owner", 2, {"update_id": 1}, False)


@unittest.skipUnless(HAS_CLIENT and os.environ.get("ASSISTANT_TEST_DATABASE_URL"), "Needs telegram extra and disposable PostgreSQL")
class TelegramRoundTrip(unittest.IsolatedAsyncioTestCase):
    async def test_overdue_reminder_after_restart(self):
        from datetime import datetime, timedelta, timezone
        from assistant_lab.reminders import ReminderTools
        from assistant_lab.channels.telegram.delivery import deliver_one
        url = os.environ["ASSISTANT_TEST_DATABASE_URL"]
        store = PostgresStore(url)
        store.initialize_schema()
        owner, bot_id = str(uuid4()), uuid4().int % 2**50
        with store.connection() as conn:
            conn.execute((Path(__file__).resolve().parents[1] / "assistant_lab/channels/telegram/schema.sql").read_text())
        self.addCleanup(self.clean, store, owner, bot_id)
        cid = store.create_conversation(owner).id
        args = {"when": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "text": "Взять документы"}
        self.assertFalse(ReminderTools(store, "another", cid).execute("create_reminder", args)["ok"])
        saved = ReminderTools(store, owner, cid).execute("create_reminder", args)
        self.assertTrue(saved["ok"])
        code = issue_link(store, owner, bot_id)
        bot = AsyncMock()
        bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=42)
        with store.connection() as conn:
            conn.execute("UPDATE assistant_lab.reminders SET due_at=now() WHERE id=%s", (saved["reminder_id"],))
        self.assertFalse(await deliver_one(store, bot, owner))
        receive(store, owner, bot_id, {"update_id": 1, "message": {
            "chat": {"type": "private", "id": 12}, "from": {"id": 12}, "text": "/start "+code}})
        restarted = PostgresStore(url)
        while await deliver_one(restarted, bot, owner):
            pass
        sends = [c for c in bot.send_message.await_args_list if c.args[1] == "Напоминание: Взять документы"]
        self.assertEqual(len(sends), 1)
        self.assertEqual(sends[0].kwargs["message_thread_id"], 42)
        self.assertFalse(sends[0].kwargs["disable_notification"])
        self.assertFalse(await deliver_one(PostgresStore(url), bot, owner))

    async def test_shared_queue_delivery_and_replay(self):
        from assistant_lab.channels.telegram.delivery import deliver_one
        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner = "tg-test-" + str(uuid4())
        bot_id = uuid4().int % 2**50
        with store.connection() as conn:
            conn.execute((Path(__file__).resolve().parents[1] / "assistant_lab/channels/telegram/schema.sql").read_text())
        self.addCleanup(self.clean, store, owner, bot_id)
        service = AssistantService(store)
        code = issue_link(store, owner, bot_id)
        def incoming(index, text, user=12, thread=None):
            receive(store, owner, bot_id, {"update_id": index, "message": {
                "chat": {"type": "private", "id": user}, "from": {"id": user},
                "text": text, "message_thread_id": thread}})
        incoming(1, "/start invalid", user=23)
        incoming(2, "/start "+code)
        incoming(3, "/start "+code, user=23)
        cid = service.new_conversation(owner).id
        first = service.submit(owner, cid, "От CLI")
        bot = AsyncMock()
        bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=42)
        bot.send_message.return_value = SimpleNamespace(message_id=51)
        while await deliver_one(store, bot, owner):
            pass
        self.assertTrue(bot.send_message.call_args.kwargs["disable_notification"])
        self.assertEqual(bot.send_message.call_args.kwargs["message_thread_id"], 42)
        def process(task, history):
            incoming(4, "Чужой", user=23, thread=42)
            incoming(5, "Из Telegram", thread=42)
            incoming(5, "Из Telegram", thread=42)
            self.assertIsNone(store.claim_task(owner))
            return "Ответ CLI"
        self.assertEqual(service.tick(process, owner).id, first.id)
        seen = []
        def reply(task, history):
            seen.extend(history)
            return "Ответ Telegram"
        second = service.tick(reply, owner)
        self.assertEqual(second.metadata["turn_number"], 2)
        self.assertEqual([r["content"] for r in seen], ["От CLI", "Ответ CLI"])
        while await deliver_one(store, bot, owner):
            pass
        self.assertEqual(len(service.history(owner, cid)), 4)
        self.assertIsNone(service.tick(reply, owner))
        self.assertEqual(bot.edit_message_text.await_count, 2)
        self.assertEqual(store.usage(owner, first.id), [])
        self.assertEqual(store.usage(owner, second.id), [])

    @staticmethod
    def clean(store, owner, bot_id):
        with store.connection() as conn:
            conn.execute("DELETE FROM assistant_lab.tg_updates WHERE bot_id=%s", (bot_id,))
            conn.execute("DELETE FROM assistant_lab.tg_cards WHERE task_id IN (SELECT id FROM assistant_lab.tasks WHERE owner_id=%s)", (owner,))
            for table in ("tg_delivery","tg_topics","tg_owner","messages","runs","tasks","conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (owner,))
