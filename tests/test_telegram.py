"""Telegram channel contract and disposable PostgreSQL round trip without LLM."""
import asyncio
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

    async def test_long_report_uses_one_document_in_the_topic(self):
        from assistant_lab.channels.telegram.reports import _send

        bot = AsyncMock()
        body = "🐘" * 2049
        await _send(bot, 12, 42, body)
        bot.send_message.assert_not_called()
        bot.send_document.assert_awaited_once()
        chat, document = bot.send_document.call_args.args
        self.assertEqual((chat, document.filename, document.data.decode("utf-8")), (12, "idle-summary.txt", body))
        self.assertEqual(bot.send_document.call_args.kwargs["message_thread_id"], 42)


@unittest.skipUnless(HAS_CLIENT and os.environ.get("ASSISTANT_TEST_DATABASE_URL"), "Needs telegram extra and disposable PostgreSQL")
class TelegramReports(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.url = os.environ["ASSISTANT_TEST_DATABASE_URL"]
        self.store = PostgresStore(self.url)
        self.store.initialize_schema()
        self.owner = f"tg-reports-{uuid4()}"
        self.other_owner = f"other-{self.owner}"
        with self.store.connection() as conn:
            conn.execute(Path("assistant_lab/channels/telegram/schema.sql").read_text(encoding="utf-8"))
            conn.execute("INSERT INTO assistant_lab.tg_owner(owner_id,bot_id) VALUES(%s,%s)",
                         (self.owner, uuid4().int % 2**50))
        self.addCleanup(self.clean)
        self.bot = AsyncMock()
        self.bot.create_forum_topic.return_value = SimpleNamespace(message_thread_id=42)
        self.bot.send_message.return_value = SimpleNamespace(message_id=51)

    def query(self, sql, *params):
        with self.store.connection() as conn:
            cursor = conn.execute(sql, params)
            return cursor.fetchall() if cursor.description else None

    def link(self):
        self.query("UPDATE assistant_lab.tg_owner SET user_id=12 WHERE owner_id=%s", self.owner)

    def clean(self):
        self.query("DELETE FROM assistant_lab.tg_owner WHERE owner_id=%s", self.owner)
        self.query("DELETE FROM assistant_lab.idle_tasks WHERE owner_id IN (%s,%s)", self.owner, self.other_owner)
        self.query("DELETE FROM assistant_lab.idle_growth_scans WHERE owner_id IN (%s,%s)", self.owner, self.other_owner)
        self.query("DELETE FROM assistant_lab.tg_delivery WHERE owner_id=%s", self.owner)
        self.query("DELETE FROM assistant_lab.tg_topics WHERE owner_id=%s", self.owner)
        self.query("DELETE FROM assistant_lab.messages WHERE owner_id=%s", self.owner)
        self.query("DELETE FROM assistant_lab.tasks WHERE owner_id=%s", self.owner)
        self.query("DELETE FROM assistant_lab.conversations WHERE owner_id=%s", self.owner)

    def complete(self, profile, target, *, owner=None):
        with self.store.idle_project(owner or self.owner, profile) as state:
            attempt = state.start(target, f"Goal for {target}", [], "base", "profile", uuid4().hex)
            state.save(attempt, status="completed", artifacts={"report": f"{profile}/{target}/report.md"})
        return attempt.run_id

    def check_due(self):
        self.query("UPDATE assistant_lab.tg_report_channels SET next_check_at=now() WHERE owner_id=%s", self.owner)

    def retry_due(self):
        self.query("UPDATE assistant_lab.tg_report_deliveries SET available_at=now() WHERE owner_id=%s", self.owner)

    def deliveries(self):
        return self.query("SELECT state,message_id FROM assistant_lab.tg_report_deliveries WHERE owner_id=%s ORDER BY id",
                          self.owner)

    async def run_delivery(self):
        from assistant_lab.channels.telegram.reports import deliver_report

        return await deliver_report(PostgresStore(self.url), self.bot, self.owner)

    async def test_empty_selection_profiles_restart_and_one_topic(self):
        self.complete("private", "excluded", owner=self.other_owner)
        self.assertFalse(await self.run_delivery())
        self.link()
        self.assertFalse(await self.run_delivery())
        self.bot.create_forum_topic.assert_not_called()
        self.bot.send_message.assert_not_called()
        self.assertEqual(self.deliveries(), [])
        timing, = self.query("""
            SELECT extract(epoch FROM next_check_at-clock_timestamp()) AS seconds
            FROM assistant_lab.tg_report_channels WHERE owner_id=%s
            """, self.owner)
        self.assertGreater(timing["seconds"], 590)
        self.assertLessEqual(timing["seconds"], 600)

        first = self.complete("profile-a", "upcoming")
        second = self.complete("profile-b", "overdue")
        self.assertFalse(await self.run_delivery())
        self.check_due()

        async def create_topic(*args):
            self.assertFalse(await self.run_delivery())
            return SimpleNamespace(message_thread_id=42)

        self.bot.create_forum_topic.side_effect = create_topic
        self.assertTrue(await self.run_delivery())
        self.assertTrue(await self.run_delivery())
        self.assertFalse(await self.run_delivery())
        first_body = self.bot.send_message.call_args.args[1]
        for expected in (first, second, "profile-a", "profile-b", "Завершено задач: 2."):
            self.assertIn(expected, first_body)
        self.assertNotIn("excluded", first_body)
        self.check_due()
        self.assertTrue(await self.run_delivery())
        heartbeat = self.bot.send_message.call_args.args[1]
        self.assertIn("За этот интервал новых завершённых результатов нет.", heartbeat)
        self.assertNotIn(first, heartbeat)
        self.assertFalse(await self.run_delivery())

        third = self.complete("profile-a", "upcoming")
        self.check_due()
        self.assertTrue(await self.run_delivery())
        self.assertFalse(await self.run_delivery())
        next_body = self.bot.send_message.call_args.args[1]
        self.assertIn(third, next_body)
        self.assertNotIn(first, next_body)
        self.assertNotIn(second, next_body)
        self.bot.create_forum_topic.assert_awaited_once_with(12, "Отчёты")
        self.assertEqual(self.bot.send_message.await_count, 3)
        self.assertTrue(all(call.kwargs["message_thread_id"] == 42 for call in self.bot.send_message.await_args_list))
        self.assertEqual(self.deliveries(), [{"state": "sent", "message_id": 51}] * 3)

    async def test_report_during_long_attempt_and_after_owner_pause(self):
        self.link()
        with self.store.idle_project(self.owner, "profile-a") as state:
            attempt = state.start("upcoming", "Показать ближайшие задания", [], "base", "profile", uuid4().hex)
            self.assertTrue(await self.run_delivery())
            self.assertTrue(await self.run_delivery())
            for tick in range(2):
                if tick:
                    self.check_due()
                    self.assertTrue(await self.run_delivery())
                body = self.bot.send_message.call_args.args[1]
                self.assertIn("profile-a/upcoming — В работе. Цель: Показать ближайшие задания", body)
                self.assertIn("За этот интервал новых завершённых результатов нет.", body)
                self.assertFalse(await self.run_delivery())

            state.save(attempt, status="paused", reason="owner_priority")
            self.check_due()
            self.assertTrue(await self.run_delivery())
            body = self.bot.send_message.call_args.args[1]
            self.assertEqual(body.count("Пауза (приоритет поручений владельца)"), 1)
            state.save(attempt, status="running", reason=None)
            state.save(attempt, status="paused", reason="publication_io")
            state.save(attempt, status="completed", reason=None, artifacts={"report": "published/report.md"})
            state.start("upcoming", "Обновить ближайшие задания", [], "new-base", "profile", uuid4().hex)

        self.check_due()
        self.assertTrue(await self.run_delivery())
        body = self.bot.send_message.call_args.args[1]
        for expected in ("Паузы и ошибки за интервал", "ошибка записи при публикации", attempt.run_id,
                         "published/report.md", "Обновить ближайшие задания"):
            self.assertIn(expected, body)
        self.assertFalse(await self.run_delivery())

    async def test_growth_search_and_saved_errors_without_new_result(self):
        self.link()
        with self.store.idle_project(self.other_owner, "private") as state:
            state.begin_growth_scan("base", "other-search")
        with self.store.idle_project(self.owner, "profile-a") as state:
            state.begin_growth_scan("base", "search")
            self.assertTrue(await self.run_delivery())
            self.assertTrue(await self.run_delivery())
            body = self.bot.send_message.call_args.args[1]
            self.assertIn("profile-a — поиск новых задач: идёт анализ проекта", body)
            self.assertNotIn("private", body)
            state.finish_growth_scan("search", "failed")
            attempt = state.start("upcoming", "Показать ближайшие задания", [], "base", "profile", uuid4().hex)
            state.save(attempt, status="failed", reason="tests_failed")

        conversation = self.store.create_conversation(self.owner)
        self.store.submit_task(self.owner, conversation.id, "Проверить приоритет")
        self.check_due()
        self.assertTrue(await self.run_delivery())
        body = self.bot.send_message.call_args.args[1]
        for expected in ("ошибка анализа", "Ошибка (tests_failed)", "Поручение владельца имеет приоритет"):
            self.assertIn(expected, body)

    async def test_definitive_temporary_failures_retry_same_report(self):
        from aiohttp import ClientConnectorError
        from aiogram.exceptions import TelegramNetworkError, TelegramRetryAfter
        from aiogram.methods import CreateForumTopic, SendMessage

        async def connection_refused(*args, **kwargs):
            try:
                raise ClientConnectorError(None, ConnectionRefusedError())
            except ClientConnectorError:
                raise TelegramNetworkError(SendMessage(chat_id=12, text="test"), "connection refused") from None

        self.link()
        self.complete("profile-a", "upcoming")
        self.bot.create_forum_topic.side_effect = [
            TelegramRetryAfter(CreateForumTopic(chat_id=12, name="Отчёты"), "wait", 60),
            SimpleNamespace(message_thread_id=42),
        ]
        self.bot.send_message.side_effect = connection_refused
        self.assertFalse(await self.run_delivery())
        self.assertFalse(await self.run_delivery())
        self.bot.create_forum_topic.assert_awaited_once()
        self.retry_due()
        self.assertTrue(await self.run_delivery())
        self.assertFalse(await self.run_delivery())
        self.assertFalse(await self.run_delivery())
        self.assertEqual(self.deliveries(), [{"state": "pending", "message_id": None}])
        self.bot.send_message.assert_awaited_once()
        failed_call = self.bot.send_message.await_args
        self.bot.send_message.side_effect = None
        self.retry_due()
        self.assertTrue(await self.run_delivery())
        self.assertFalse(await self.run_delivery())
        self.assertEqual(failed_call, self.bot.send_message.await_args)
        self.assertEqual(self.bot.send_message.await_count, 2)
        self.assertEqual(self.deliveries(), [{"state": "sent", "message_id": 51}])

    async def test_restart_after_interrupted_send_does_not_repeat_unknown_post(self):
        self.link()
        self.complete("profile-a", "upcoming")
        self.assertTrue(await self.run_delivery())
        self.bot.send_message.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.run_delivery()
        self.assertEqual(self.deliveries(), [{"state": "sending", "message_id": None}])
        self.assertFalse(await self.run_delivery())
        self.assertEqual(self.deliveries(), [{"state": "unknown", "message_id": None}])
        self.bot.send_message.assert_awaited_once()
        self.bot.create_forum_topic.assert_awaited_once()
        self.bot.send_message.side_effect = None
        self.check_due()
        self.assertTrue(await self.run_delivery())
        self.assertNotIn("Завершено задач:", self.bot.send_message.call_args.args[1])
        self.assertEqual(self.deliveries(), [{"state": "unknown", "message_id": None},
                                             {"state": "sent", "message_id": 51}])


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
