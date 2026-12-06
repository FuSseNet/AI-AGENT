"""Persistence boundaries; real PostgreSQL tests require an explicit test DSN."""

from contextlib import contextmanager
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from assistant_lab.dashboard import render_dashboard
from assistant_lab.storage import PostgresStore, StorageError, StorageUnavailable


class StorageBoundaryTests(unittest.TestCase):
    def test_driver_error_cannot_disclose_connection_string(self):
        secret = "postgresql://owner:DO_NOT_DISCLOSE@localhost/app"
        driver = SimpleNamespace(connect=Mock(side_effect=RuntimeError(secret)))
        with patch.dict("sys.modules", {"psycopg": driver, "psycopg.rows": SimpleNamespace(dict_row=object())}):
            with self.assertRaises(StorageUnavailable) as caught:
                with PostgresStore(secret).connection():
                    pass
        self.assertNotIn("DO_NOT_DISCLOSE", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)

    def test_invalid_messages_are_rejected_before_connection(self):
        store = PostgresStore("postgresql://unused")
        store.connection = Mock(side_effect=AssertionError("No database call expected"))
        conversation_id = str(uuid4())
        cases = [("system", "New authority", {}), ("developer", "rules", {}),
                 ("user", None, {}), ("user", "x" * 65_537, {}),
                 ("tool", "ok", {}), ("user", "ok", {"tool_call_id": "x"}),
                 ("assistant", None, {"tool_calls": "wrong"}),
                 ("user", "x\x00y", {})]
        for role, content, options in cases:
            with self.subTest(role=role, options=options):
                with self.assertRaises(StorageError):
                    store.append_message("owner", conversation_id, role, content, **options)
        store.connection.assert_not_called()

    def test_invalid_task_metadata_cannot_open_connection(self):
        store = PostgresStore("postgresql://unused")
        store.connection = Mock(side_effect=AssertionError())
        for metadata in (["not-object"], {"value": float("nan")}, {"value": object()}):
            with self.subTest(metadata=type(metadata).__name__):
                with self.assertRaises(StorageError):
                    store.submit_task("owner", str(uuid4()), "goal", metadata)
        store.connection.assert_not_called()

    def test_usage_has_only_approved_metadata_and_preserves_unknown(self):
        store = PostgresStore("postgresql://unused")
        connection = Mock()

        @contextmanager
        def capture():
            yield connection

        store.connection = capture
        store.record_usage("owner", str(uuid4()), str(uuid4()), {
            "model": "local", "input_tokens": None, "output_tokens": 9,
            "messages": "PRIVATE", "api_key": "SECRET", "duration_ms": 4.5,
        })
        import json
        record = json.loads(connection.execute.call_args.args[1][-1])
        self.assertEqual(record, {"model": "local", "input_tokens": None,
                                  "output_tokens": 9, "duration_ms": 4.5})
        self.assertNotIn("total_tokens", record)

    def test_usage_rejects_negative_boolean_and_nonfinite_values(self):
        store = PostgresStore("postgresql://unused")
        store.connection = Mock(side_effect=AssertionError())
        for record in ({"input_tokens": True}, {"output_tokens": -1},
                       {"total_tokens": 2.5}, {"duration_ms": float("inf")}):
            with self.assertRaises(StorageError):
                store.record_usage("owner", str(uuid4()), str(uuid4()), record)
        store.connection.assert_not_called()

    def test_ui_readers_reject_invalid_profile_or_cursor_before_connection(self):
        store = PostgresStore("postgresql://unused")
        store.connection = Mock(side_effect=AssertionError("No database expected"))
        cid = str(uuid4())
        for reader in (store.active_chat_tasks, store.conversation_usage):
            with self.assertRaises(StorageError):
                reader("", cid)
            with self.assertRaises(StorageError):
                reader("owner", "invalid-id")
        for cursor in (-1, True, 0.1, "1", 2**63):
            with self.assertRaises(StorageError):
                store.messages_after("owner", cid, cursor)
        store.connection.assert_not_called()


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"),
                     "Set ASSISTANT_TEST_DATABASE_URL for a disposable PostgreSQL + pgvector database")
class PostgresIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.store.initialize_schema()
        self.owner = "test-" + str(uuid4())

    def tearDown(self):
        with self.store.connection() as conn:
            for table in ("operations", "model_usage", "messages", "runs", "tasks", "conversations", "memories",
                          "idle_tasks"):
                # Identifiers here are literal constants, never user input.
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (self.owner,))

    def test_idle_results_reads_only_current_completed_attempts_for_owner_and_project(self):
        with self.store.idle_project(self.owner, "profile-a") as state:
            view = state.start("upcoming", "View", [], "view-base", "profile-a", uuid4().hex)
            state.save(view, status="completed", artifacts={"view": "views/upcoming/view.json"})
            old = state.start("completed", "Old result", [], "old-base", "profile-a", uuid4().hex)
            state.save(old, status="completed")
            newest = state.start("completed", "Retry", [], "new-base", "profile-a", uuid4().hex)
            state.save(newest, status="paused", reason="owner_priority")
        with self.store.idle_project(self.owner, "profile-b") as state:
            patch = state.start("overdue", "Patch", [], "patch-base", "profile-b", uuid4().hex)
            state.save(patch, status="completed", artifacts={"patch": "patches/overdue/change.patch"})
            failed = state.start("other", "Failed", [], "patch-base", "profile-b", uuid4().hex)
            state.save(failed, status="failed")

        rows = self.store.idle_results(self.owner)
        self.assertEqual([(row["project"], row["target"], row["run_id"]) for row in rows],
                         [("profile-a", "upcoming", view.run_id), ("profile-b", "overdue", patch.run_id)])
        self.assertEqual(rows[1]["artifacts"], {"patch": "patches/overdue/change.patch"})
        self.assertEqual(rows, self.store.idle_results(self.owner))
        self.assertEqual(rows[1:], self.store.idle_results(self.owner, "profile-b"))
        self.assertEqual([], self.store.idle_results(self.owner, "missing"))
        self.assertEqual([], self.store.idle_results("other-" + self.owner))

    def test_idle_task_and_attempt_history_survive_reconnection(self):
        other = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        conversation = self.store.create_conversation(self.owner)
        task = self.store.submit_task(self.owner, conversation.id, "Private owner prompt")
        with self.store.idle_project(self.owner, "study-planner") as state:
            self.assertEqual(state.attempts(), {})
            with other.idle_project(self.owner, "study-planner") as busy:
                self.assertIsNone(busy)
            with other.idle_project(self.owner, "other-project") as independent:
                self.assertIsNotNone(independent)
            idle = state.start("upcoming", "<Upcoming>", ["Check order"], "base", "identity", uuid4().hex)
            state.save(idle, status="paused", reason="owner_priority", checkpoint={"rule": {"ok": True}})
            with self.store.idle_publication(self.owner, state=state) as allowed:
                self.assertFalse(allowed)
        rows = other.dashboard(self.owner)
        idle_row = next(row for row in rows if row["kind"] == "idle")
        self.assertEqual((idle_row["id"], idle_row["status"], idle_row["attempt"], idle_row["reason"]),
                         (idle.task_id, "paused", 1, "owner_priority"))
        self.assertIsNone(idle_row["requests"])
        html = render_dashboard(rows)
        self.assertIn("&lt;Upcoming&gt;", html)
        self.assertNotIn("Private owner prompt", html)
        self.assertEqual(other.dashboard("other-" + self.owner), [])
        self.assertEqual(other.claim_task(self.owner).id, task.id)
        other.finish_task(self.owner, task.id, "completed", {})

        with other.idle_project(self.owner, "study-planner") as state:
            saved = state.attempts()["upcoming"]
            self.assertEqual(saved.checkpoint, {"rule": {"ok": True}})
            with other.idle_publication(self.owner, state=state) as allowed:
                self.assertTrue(allowed)
            saved = state.save(saved, status="running", reason=None)
            state.save(saved, status="failed", reason="test_error")
            retry = state.start("upcoming", "<Upcoming>", ["Check order"], "base", "identity", uuid4().hex)
            self.assertEqual(retry.task_id, saved.task_id)
            self.assertEqual(retry.attempt, 2)
            state.save(retry, status="completed", artifacts={"report": "views/upcoming/report.md"})
        row = next(row for row in self.store.dashboard(self.owner) if row["kind"] == "idle")
        self.assertEqual((row["status"], row["attempt"]), ("completed", 2))
        latest, first = row["attempts"]
        self.assertEqual(latest["status"], "completed")
        self.assertEqual([entry["status"] for entry in first["transitions"]],
                         ["running", "paused", "running", "failed"])

    def test_history_survives_new_store_and_owner_isolation(self):
        conversation = self.store.create_conversation(self.owner)
        self.store.append_message(self.owner, conversation.id, "user", "Первый вопрос")
        self.store.append_message(self.owner, conversation.id, "assistant", "Ответ")
        other = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.assertEqual(other.history(self.owner, conversation.id), [
            {"role": "user", "content": "Первый вопрос"}, {"role": "assistant", "content": "Ответ"}])
        with self.assertRaises(StorageError):
            other.history("other-owner", conversation.id)

    def test_ui_conversation_readers_titles_pagination_and_scope(self):
        conversation = self.store.create_conversation(self.owner)
        task = self.store.submit_task(self.owner, conversation.id, "First goal")
        self.assertEqual(self.store.list_conversations(self.owner)[0]["title"], "First goal")
        self.store.rename_conversation(self.owner, conversation.id, "New name")
        self.assertEqual(self.store.list_conversations(self.owner)[0]["custom_title"], "New name")
        self.assertEqual(self.store.active_chat_tasks(self.owner, conversation.id)[0]["status"], "queued")
        self.assertEqual(self.store.conversation_usage(self.owner, conversation.id), {"tokens": 0, "unknown": 0})
        self.store.append_message(self.owner, conversation.id, "user", "Question")
        self.store.append_message(self.owner, conversation.id, "assistant", "Answer")
        first = self.store.messages_after(self.owner, conversation.id, 0)
        self.assertEqual([r["sequence"] for r in first], [1, 2])
        self.assertEqual(self.store.messages_after(self.owner, conversation.id, 1)[0]["content"], "Answer")
        self.assertEqual(self.store.messages_after(self.owner, conversation.id, 2), [])
        for reader in (self.store.active_chat_tasks, self.store.conversation_usage):
            with self.assertRaises(StorageError):
                reader("another-owner", conversation.id)
        with self.assertRaises(StorageError):
            self.store.rename_conversation("another-owner", conversation.id, "Hijack")
        with self.assertRaises(StorageError):
            self.store.messages_after("another-owner", conversation.id, 0)
        self.assertEqual(self.store.list_conversations("another-owner"), [])

    def test_queue_serializes_conversation_and_records_run_operation_and_usage(self):
        conversation = self.store.create_conversation(self.owner)
        first = self.store.submit_task(self.owner, conversation.id, "First")
        second = self.store.submit_task(self.owner, conversation.id, "Second")
        self.assertEqual(self.store.history(self.owner, conversation.id), [])
        task = self.store.claim_task(self.owner)
        self.assertEqual(task.id, first.id)
        self.assertEqual(task.status, "running")
        self.assertIsNotNone(task.run_id)
        self.assertIsNone(self.store.claim_task(self.owner))
        operation = self.store.begin_operation(self.owner, task.id, task.run_id, "read_file", {"path": "README.md"})
        self.store.finish_operation(self.owner, operation, "completed", {"ok": True})
        with self.assertRaises(StorageError):
            self.store.finish_operation(self.owner, operation, "completed", {"ok": True})
        self.store.record_usage(self.owner, task.id, task.run_id, {"model": "test", "input_tokens": None})
        self.assertIsNone(self.store.usage(self.owner, task.id)[0]["input_tokens"])
        done = self.store.finish_task(self.owner, task.id, "completed", {"text": "Done"},
                                      expected_run_id=task.run_id, assistant_text="Done")
        self.assertEqual(done.status, "completed")
        self.assertEqual(self.store.claim_task(self.owner).id, second.id)
        with self.assertRaises(StorageError):
            self.store.finish_task(self.owner, task.id, "completed")

    def test_idle_publication_yields_to_submissions_and_running_tasks(self):
        conversation = self.store.create_conversation(self.owner)
        with self.store.idle_publication(self.owner) as allowed:
            self.assertTrue(allowed)

        with self.store.connection() as conn:
            # Telegram enqueues within its own update transaction.
            task = self.store.enqueue(conn, self.owner, conversation.id, "Incoming", "{}")
            self.assertFalse(self.store.has_active_tasks(self.owner))
            with self.store.idle_publication(self.owner) as allowed:
                self.assertFalse(allowed)

        self.assertTrue(self.store.has_active_tasks(self.owner))
        with self.store.idle_publication(self.owner) as allowed:
            self.assertFalse(allowed)
        with self.store.idle_publication("another-" + self.owner) as allowed:
            self.assertTrue(allowed)

        running = self.store.claim_task(self.owner)
        self.assertEqual(running.id, task.id)
        with self.store.idle_publication(self.owner) as allowed:
            self.assertFalse(allowed)
        self.store.finish_task(self.owner, running.id, "completed", expected_run_id=running.run_id)
        with self.store.idle_publication(self.owner) as allowed:
            self.assertTrue(allowed)

    def test_skip_locked_can_choose_another_conversation(self):
        first = self.store.create_conversation(self.owner)
        second = self.store.create_conversation(self.owner)
        self.store.submit_task(self.owner, first.id, "Locked")
        free = self.store.submit_task(self.owner, second.id, "Available")
        with self.store.connection() as lock:
            lock.execute("SELECT id FROM assistant_lab.conversations WHERE id=%s::uuid FOR UPDATE", (first.id,))
            self.assertEqual(self.store.claim_task(self.owner).id, free.id)

    def test_cancel_queue_and_dashboard_preserve_owner_scope_and_unknown_usage(self):
        conversation = self.store.create_conversation(self.owner)
        canceled = self.store.submit_task(self.owner, conversation.id, "Cancel me")
        with self.assertRaises(StorageError):
            self.store.cancel_queued("another-owner", canceled.id)
        self.assertEqual(self.store.cancel_queued(self.owner, canceled.id).status, "canceled")
        queued = self.store.submit_task(self.owner, conversation.id, "Run me")
        task = self.store.claim_task(self.owner)
        self.assertEqual(task.id, queued.id)
        with self.assertRaises(StorageError):
            self.store.cancel_queued(self.owner, task.id)
        self.store.record_usage(self.owner, task.id, task.run_id,
                                {"total_tokens": None, "reserved_tokens": 321, "usage_known": False})
        rows = self.store.dashboard(self.owner)
        active = next(r for r in rows if r["id"] == task.id)
        self.assertEqual(active["unknown_requests"], 1)
        self.assertEqual(active["unknown_reserve"], 321)
        self.assertEqual(active["measured_tokens"], 0)
        self.assertEqual(self.store.dashboard("another-owner"), [])


if __name__ == "__main__":
    unittest.main()
