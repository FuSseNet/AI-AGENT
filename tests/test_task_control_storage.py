"""Durable task control and real PostgreSQL fencing; no model/network services."""
from contextlib import contextmanager
import os
import unittest
from unittest.mock import Mock
from uuid import uuid4

from assistant_lab.storage import PostgresStore, RunGuard, StorageError, StorageUnavailable


class TaskControlBoundaryTests(unittest.TestCase):
    def test_bad_control_inputs_do_not_connect(self):
        store = PostgresStore("postgresql://unused")
        store.connection = Mock(side_effect=AssertionError("No SQL expected"))
        tid, rid = str(uuid4()), str(uuid4())
        for callback in (
            lambda: store.claim_task("owner", lease_seconds=True),
            lambda: store.claim_task("owner", lease_seconds=1),
            lambda: store.heartbeat("owner", tid, rid, lease_seconds=3601),
            lambda: store.request_cancel("", tid),
            lambda: store.resume_task("owner", tid, ""),
            lambda: store.resume_task("owner", tid, "x" * 16_385),
            lambda: store.task_inputs("owner", "invalid"),
            lambda: store.recover_expired("owner", limit=True),
            lambda: store.recover_expired("owner", include_legacy="yes"),
        ):
            with self.subTest(callback=callback), self.assertRaises(StorageError):
                callback()
        store.connection.assert_not_called()

    def test_guard_liveness_never_reconnects_or_exposes_error_text(self):
        conn = Mock(closed=False)
        conn.execute.side_effect = RuntimeError("private DSN/password")
        guard = RunGuard(conn, True)
        with self.assertRaises(StorageUnavailable) as caught:
            guard.check()
        self.assertNotIn("password", str(caught.exception))
        conn.execute.assert_called_once_with("SELECT 1")
        with self.assertRaises(StorageError):
            RunGuard(conn, False).check()


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"),
                     "Requires explicitly selected disposable PostgreSQL")
class TaskControlPostgresTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.store.initialize_schema()
        self.owner = "task-control-test-" + str(uuid4())
        self.cid = self.store.create_conversation(self.owner).id

    def tearDown(self):
        with self.store.connection() as conn:
            for table in ("operations", "model_usage", "messages", "runs", "tasks", "conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (self.owner,))

    def claim(self, goal="Original goal", metadata=None):
        queued = self.store.submit_task(self.owner, self.cid, goal, metadata)
        task = self.store.claim_task(self.owner)
        self.assertEqual(task.id, queued.id)
        return task

    def expire(self, task):
        with self.store.connection() as conn:
            conn.execute("UPDATE assistant_lab.tasks SET lease_expires_at=clock_timestamp()-interval '1 second' "
                         "WHERE id=%s::uuid", (task.id,))

    def waiting(self, task, question="Which project?"):
        return self.store.finish_task(self.owner, task.id, "waiting_input", {"text": question},
                                      expected_run_id=task.run_id, assistant_text=question)

    def test_guard_is_exclusive_and_live_session_prevents_expiry_takeover(self):
        task = self.claim()
        operation = self.store.begin_operation(self.owner, task.id, task.run_id, "run_shell", {})
        with self.store.run_guard(self.owner, task.id, task.run_id) as first:
            self.assertTrue(first)
            first.check()
            with self.store.run_guard(self.owner, task.id, task.run_id) as second:
                self.assertFalse(second)
            self.expire(task)
            self.assertEqual(self.store.heartbeat(self.owner, task.id, task.run_id),
                             {"active": False, "cancel_requested": False})
            self.assertEqual(self.store.recover_expired(self.owner), [])
        recovered = self.store.recover_expired(self.owner)
        self.assertEqual([x.id for x in recovered], [task.id])
        self.assertEqual(recovered[0].status, "interrupted")
        self.assertEqual(recovered[0].error_code, "worker_lost")
        self.assertTrue(recovered[0].result["requires_review"])
        with self.store.connection() as conn:
            row = conn.execute("SELECT state FROM assistant_lab.operations WHERE id=%s::uuid", (operation,)).fetchone()
        self.assertEqual(row["state"], "unknown")
        self.assertEqual(self.store.recover_expired(self.owner), [])

    def test_guard_detects_loss_of_original_session(self):
        task = self.claim()
        with self.store.run_guard(self.owner, task.id, task.run_id) as guard:
            pid = guard._connection.info.backend_pid
            with self.store.connection() as conn:
                self.assertTrue(conn.execute("SELECT pg_terminate_backend(%s) AS stopped", (pid,)).fetchone()["stopped"])
            with self.assertRaises((StorageError, StorageUnavailable)):
                guard.check()

    def test_heartbeat_fences_owner_run_and_expired_lease(self):
        task = self.claim()
        self.assertEqual(self.store.heartbeat("other-owner", task.id, task.run_id)["active"], False)
        self.assertEqual(self.store.heartbeat(self.owner, task.id, str(uuid4()))["active"], False)
        self.assertEqual(self.store.heartbeat(self.owner, task.id, task.run_id),
                         {"active": True, "cancel_requested": False})
        self.expire(task)
        self.assertFalse(self.store.heartbeat(self.owner, task.id, task.run_id)["active"])
        with self.assertRaises(StorageError):
            self.store.begin_operation(self.owner, task.id, task.run_id, "write_file", {})

    def test_lost_attempt_unblocks_next_task_without_automatic_retry(self):
        task = self.claim()
        next_task = self.store.submit_task(self.owner, self.cid, "Next independent task")
        self.expire(task)
        self.assertEqual(self.store.recover_expired("another-owner"), [])
        recovered = self.store.recover_expired(self.owner)
        self.assertEqual(recovered[0].id, task.id)
        self.assertFalse(recovered[0].result["requires_review"])
        self.assertEqual(self.store.claim_task(self.owner).id, next_task.id)
        with self.assertRaises(StorageError):
            self.store.begin_operation(self.owner, task.id, task.run_id, "write_file", {})
        with self.assertRaises(StorageError):
            self.store.finish_task(self.owner, task.id, "completed", expected_run_id=task.run_id)
        # Late accounting is retained even though this run can no longer act.
        self.store.record_usage(self.owner, task.id, task.run_id, {"total_tokens": None, "reserved_tokens": 30})
        self.assertEqual(len(self.store.usage(self.owner, task.id)), 1)

    def test_cancel_request_wins_completion_and_preserves_uncertain_effect(self):
        task = self.claim()
        self.store.begin_operation(self.owner, task.id, task.run_id, "run_shell", {})
        with self.assertRaises(StorageError):
            self.store.request_cancel("another-owner", task.id)
        pending = self.store.request_cancel(self.owner, task.id)
        self.assertEqual(pending.status, "running")
        self.assertIsNotNone(pending.cancel_requested_at)
        self.assertTrue(self.store.heartbeat(self.owner, task.id, task.run_id)["cancel_requested"])
        with self.assertRaises(StorageError):
            self.store.begin_operation(self.owner, task.id, task.run_id, "write_file", {})
        done = self.store.finish_task(self.owner, task.id, "completed", {"text": "FALSE SUCCESS"},
                                      expected_run_id=task.run_id, assistant_text="FALSE SUCCESS")
        self.assertEqual(done.status, "canceled")
        self.assertTrue(done.result["requires_review"])
        self.assertNotIn("FALSE SUCCESS", str(done.result))
        self.assertNotIn("FALSE SUCCESS", str(self.store.history(self.owner, self.cid)))
        self.assertEqual(self.store.request_cancel(self.owner, task.id).status, "canceled")

    def test_resume_retains_task_grants_and_records_each_turn_once(self):
        metadata = {"kind": "workflow", "projects": ["/explicit/project"], "mode": "auto_plan"}
        task = self.claim("Original goal", metadata)
        history, current = self.store.prepare_attempt(self.owner, task.id, task.run_id)
        self.assertEqual((history, current), ([], "Original goal"))
        self.assertEqual(self.store.prepare_attempt(self.owner, task.id, task.run_id), ([], "Original goal"))
        self.waiting(task)
        queued = self.store.submit_task(self.owner, self.cid, "Later goal")
        self.assertIsNone(self.store.claim_task(self.owner))
        with self.assertRaises(StorageError):
            self.store.resume_task("another-owner", task.id, "Answer")
        resumed = self.store.resume_task(self.owner, task.id, "Use the first project")
        self.assertEqual(resumed.id, task.id)
        self.assertEqual(resumed.goal, "Original goal")
        self.assertEqual(resumed.metadata, task.metadata)
        self.assertEqual(resumed.input_revision, 1)
        self.assertIsNone(resumed.run_id)
        with self.assertRaises(StorageError):
            self.store.resume_task(self.owner, task.id, "Duplicate reply")
        claimed = self.store.claim_task(self.owner)
        self.assertEqual(claimed.id, task.id)
        self.assertNotEqual(claimed.run_id, task.run_id)
        history, current = self.store.prepare_attempt(self.owner, task.id, claimed.run_id)
        self.assertEqual(current, "Use the first project")
        self.assertEqual([m["content"] for m in history], ["Original goal", "Which project?"])
        self.store.prepare_attempt(self.owner, task.id, claimed.run_id)
        self.assertEqual(len(self.store.history(self.owner, self.cid)), 3)
        self.assertEqual(self.store.task_inputs(self.owner, task.id), [
            {"revision": 1, "question": "Which project?", "answer": "Use the first project"}])
        with self.assertRaises(StorageError):
            self.store.task_inputs("another-owner", task.id)
        self.store.finish_task(self.owner, task.id, "completed", expected_run_id=claimed.run_id)
        self.assertEqual(self.store.claim_task(self.owner).id, queued.id)

    def test_cancel_queued_or_waiting_releases_conversation(self):
        queued = self.store.submit_task(self.owner, self.cid, "Cancel before start")
        self.assertEqual(self.store.request_cancel(self.owner, queued.id).status, "canceled")
        task = self.claim()
        self.waiting(task)
        next_task = self.store.submit_task(self.owner, self.cid, "After cancellation")
        self.assertIsNone(self.store.claim_task(self.owner))
        self.assertEqual(self.store.request_cancel(self.owner, task.id).status, "canceled")
        self.assertEqual(self.store.claim_task(self.owner).id, next_task.id)

    def test_legacy_recovery_is_explicit_and_never_automatically_requeues(self):
        task = self.claim()
        with self.store.connection() as conn:
            conn.execute("UPDATE assistant_lab.tasks SET lease_expires_at=NULL WHERE id=%s::uuid", (task.id,))
        self.assertEqual(self.store.recover_expired(self.owner), [])
        recovered = self.store.recover_expired(self.owner, include_legacy=True)
        self.assertEqual([x.id for x in recovered], [task.id])
        self.assertEqual(recovered[0].status, "interrupted")

    def test_sandbox_recovery_requires_snapshot_review_even_without_unknown_operation(self):
        task = self.claim(metadata={"kind": "sandbox", "snapshot_id": "fixture-snapshot"})
        self.expire(task)
        recovered = self.store.recover_expired(self.owner)
        self.assertTrue(recovered[0].result["requires_review"])

    def test_expired_attempt_cannot_report_success_even_without_recovery(self):
        task = self.claim()
        self.expire(task)
        done = self.store.finish_task(self.owner, task.id, "completed", {"text": "DONE"},
                                      expected_run_id=task.run_id, assistant_text="DONE")
        self.assertEqual(done.status, "interrupted")
        self.assertEqual(done.error_code, "worker_lease_lost")
        self.assertFalse(done.result["requires_review"])


if __name__ == "__main__":
    unittest.main()
