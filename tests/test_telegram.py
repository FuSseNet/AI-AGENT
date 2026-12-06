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
    @unittest.skipUnless(importlib.util.find_spec("textual"), "Requires TUI extra")
    async def test_persistent_workspace_and_queued_tasks(self):
        from tempfile import TemporaryDirectory
        from assistant_lab.sandbox import SnapshotManager
        from assistant_lab.tui.app import ChatApp
        from assistant_lab.storage import StorageError

        url = os.environ["ASSISTANT_TEST_DATABASE_URL"]
        store = PostgresStore(url)
        store.initialize_schema()
        owner, bot_id = str(uuid4()), uuid4().int % 2**50
        with store.connection() as conn:
            conn.execute(Path("assistant_lab/channels/telegram/schema.sql").read_text(encoding="utf8"))
        self.addCleanup(self.clean, store, owner, bot_id)
        service = AssistantService(store)
        cid = service.new_conversation(owner).id
        other = service.new_conversation(owner).id
        with store.connection() as conn:
            conn.execute("INSERT INTO assistant_lab.tg_owner(owner_id,bot_id,user_id) VALUES(%s,%s,12)", (owner,bot_id))
            conn.execute("INSERT INTO assistant_lab.tg_topics VALUES(%s,%s,'Demo',42)", (cid,owner))

        def incoming(index, text):
            receive(PostgresStore(url), owner, bot_id, {"update_id": index, "message": {
                "chat": {"type": "private", "id": 12}, "from": {"id": 12}, "text": text, "message_thread_id": 42}})

        with TemporaryDirectory() as tmp, patch.dict(os.environ, {"ASSISTANT_SNAPSHOT_STORE": str(Path(tmp)/"snapshots")}):
            source = Path(tmp)/"project"
            source.mkdir()
            manager = SnapshotManager(Path(tmp)/"snapshots")
            manager.create(source, task_id="demo-a", mode="edit")
            manager.create(source, task_id="demo-b", mode="read")
            app = ChatApp(service, owner)
            async with app.run_test() as pilot:
                app.select_chat(cid)
                app.action_snapshot()
                await pilot.pause()
                await pilot.press("down","enter")
                await pilot.pause()
                self.assertIn("demo-a", str(app.query_one("#snapshot").content))
            restarted = ChatApp(AssistantService(PostgresStore(url)), owner)
            async with restarted.run_test():
                restarted.select_chat(cid)
                await restarted.sync_view()
                self.assertIn("demo-a · edit", str(restarted.query_one("#snapshot").content))
            incoming(1, "/where")
            with store.connection() as conn:
                row = conn.execute("SELECT payload FROM assistant_lab.tg_delivery WHERE owner_id=%s ORDER BY id DESC LIMIT 1",
                                   (owner,)).fetchone()
                self.assertIn("demo-a · edit", row["payload"]["text"])
            incoming(2,"Первое")
            service.bind_snapshot(owner,cid,"demo-b",manager)
            service.submit(owner,cid,"Второе")
            def check(task, expected):
                self.assertEqual((task.metadata["kind"],task.metadata["snapshot_id"],task.metadata["snapshot_revision"]),
                                 ("sandbox",*expected))
                return "Готово"
            for expected in (("demo-a",1),("demo-b",2)):
                result = service.tick(lambda task, history: check(task,expected),owner)
                self.assertEqual(result.status,"completed")
            with self.assertRaises(StorageError):
                service.bind_snapshot("other-owner",cid,None,manager)
            self.assertNotIn("snapshot_id",service.submit(owner,other,"Другой чат").metadata)
            (manager.root/"demo-b").rename(manager.root/"moved")
            incoming(3,"/where")
            with store.connection() as conn:
                row = conn.execute("SELECT payload FROM assistant_lab.tg_delivery WHERE owner_id=%s ORDER BY id DESC LIMIT 1",
                                   (owner,)).fetchone()
                self.assertIn("недоступен",row["payload"]["text"])
            service.bind_snapshot(owner,cid,None,manager)
            self.assertNotIn("snapshot_id",service.submit(owner,cid,"Без снимка").metadata)

    @unittest.skipUnless(importlib.util.find_spec("textual"), "Requires TUI extra")
    async def test_cancel_series_from_chat_reminder_list(self):
        from datetime import datetime, timedelta, timezone
        from textual.app import App
        from textual.widgets import Button, OptionList
        from assistant_lab.reminders import active_reminders, cancel_reminder, schedule
        from assistant_lab.tui.reminder_list import ReminderList
        from assistant_lab.channels.telegram.delivery import enqueue_due

        store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        store.initialize_schema()
        owner, bot_id = str(uuid4()), uuid4().int % 2**50
        self.addCleanup(self.clean, store, owner, bot_id)
        cid = store.create_conversation(owner).id
        other = store.create_conversation(owner).id
        when = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
        series = schedule(store, owner, cid, when, "Проверить расписание", "daily")["reminder_id"]
        single = schedule(store, owner, other, when, "Разовое")["reminder_id"]
        with store.connection() as conn:
            conn.execute(Path("assistant_lab/channels/telegram/schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO assistant_lab.tg_owner(owner_id,bot_id,user_id) VALUES (%s,%s,1)", (owner,bot_id))
            conn.execute("UPDATE assistant_lab.reminders SET due_at=now() WHERE owner_id=%s", (owner,))
            enqueue_due(conn, owner)
        self.assertFalse(cancel_reminder(store, owner, other, series))
        app = App()
        async with app.run_test() as pilot:
            panel = ReminderList(store, owner, cid)
            app.push_screen(panel)
            await pilot.pause()
            self.assertEqual(panel.query_one(OptionList).option_count, 1)
            self.assertEqual(str(panel.query_one(Button).label), "Отменить всю серию")
            await pilot.press("enter", "enter")
            await pilot.pause()
            self.assertEqual(panel.query_one(OptionList).option_count, 0)
        self.assertEqual(len(active_reminders(store, owner, other)), 1)
        self.assertTrue(cancel_reminder(store, owner, other, single))
        self.assertFalse(cancel_reminder(store, owner, other, single))
        with store.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM assistant_lab.tg_delivery WHERE owner_id=%s", (owner,)).fetchone())

    async def test_overdue_reminder_after_restart(self):
        await self.check_overdue("once")

    async def test_daily_reminder_after_missed_days(self):
        await self.check_overdue("daily")

    async def check_overdue(self, repeat):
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
        args = {"when": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "text": "Взять документы",
                "repeat": repeat}
        self.assertFalse(ReminderTools(store, "another", cid).execute("create_reminder", args)["ok"])
        saved = ReminderTools(store, owner, cid).execute("create_reminder", args)
        self.assertTrue(saved["ok"])
        code = issue_link(store, owner, bot_id)
        bot = AsyncMock()
        bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=42)
        with store.connection() as conn:
            missed = datetime.now(timezone.utc) - timedelta(days=3, hours=2)
            conn.execute("UPDATE assistant_lab.reminders SET due_at=%s WHERE id=%s", (missed, saved["reminder_id"]))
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
        if repeat == "daily":
            with store.connection() as conn:
                row = conn.execute("SELECT due_at,queued_at FROM assistant_lab.reminders WHERE id=%s",
                                   (saved["reminder_id"],)).fetchone()
                self.assertEqual(row["due_at"], missed + timedelta(days=4))
                self.assertIsNone(row["queued_at"])
                conn.execute("UPDATE assistant_lab.reminders SET due_at=now() WHERE id=%s", (saved["reminder_id"],))
            bot.send_message.reset_mock()
            self.assertTrue(await deliver_one(PostgresStore(url), bot, owner))
            self.assertFalse(await deliver_one(store, bot, owner))
            bot.send_message.assert_awaited_once()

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
        bot.create_forum_topic.assert_awaited_once_with(12, "От CLI")
        store.rename_conversation(owner, cid, "Название из TUI")
        self.assertTrue(await deliver_one(store, bot, owner))
        bot.edit_forum_topic.assert_awaited_once_with(12, 42, name="Название из TUI")
        receive(store, owner, bot_id, {"update_id": 6, "message": {
            "chat": {"type":"private","id":12}, "from":{"id":12}, "message_thread_id":42,
            "forum_topic_edited":{"name":"Название из Telegram"}}})
        self.assertEqual(service.list_conversations(owner)[0]["title"], "Название из Telegram")
        self.assertFalse(await deliver_one(store, bot, owner))

    @staticmethod
    def clean(store, owner, bot_id):
        with store.connection() as conn:
            conn.execute("DELETE FROM assistant_lab.tg_updates WHERE bot_id=%s", (bot_id,))
            conn.execute("DELETE FROM assistant_lab.tg_cards WHERE task_id IN (SELECT id FROM assistant_lab.tasks WHERE owner_id=%s)", (owner,))
            for table in ("tg_delivery","tg_topics","tg_owner","messages","runs","tasks","conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (owner,))
