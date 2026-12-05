"""Durable worker lifecycle against an explicitly selected test PostgreSQL.

No model or Telegram is used. The crash fixture is trusted Python, receives
credentials only through stdin, and terminates only its own child process.
"""
from contextlib import contextmanager
import json
import os
import subprocess
import sys
from threading import Event, Thread
import time
import unittest
from uuid import uuid4

from assistant_lab.service import AssistantService, ExecutionOutcome
from assistant_lab.storage import PostgresStore, StorageError
from assistant_lab.task_control import checkpoint


CRASH_WORKER = r'''
import json, sys, time
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore
from assistant_lab.task_control import checkpoint
config = json.load(sys.stdin)
store = PostgresStore(config["dsn"])
service = AssistantService(store, lease_seconds=3, heartbeat_seconds=0.2)
def hang(task, history):
    store.begin_operation(task.owner_id, task.id, task.run_id, "run_shell", {"argument_count": 0})
    while True:
        checkpoint()
        time.sleep(0.05)
try:
    service.tick(hang, config["owner"])
except BaseException as error:
    print(type(error).__name__, file=sys.stderr)
    raise SystemExit(2)
'''


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"),
                     "Requires explicitly selected disposable PostgreSQL")
class WorkerServicePostgresTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.store.initialize_schema()
        self.owner = "worker-service-test-" + str(uuid4())
        self.service = AssistantService(self.store, lease_seconds=3, heartbeat_seconds=0.2)
        self.cid = self.service.new_conversation(self.owner).id

    def tearDown(self):
        with self.store.connection() as conn:
            for table in ("operations", "model_usage", "messages", "runs", "tasks", "conversations"):
                conn.execute(f"DELETE FROM assistant_lab.{table} WHERE owner_id=%s", (self.owner,))

    def submit(self, goal="Original goal", metadata=None):
        return self.service.submit(self.owner, self.cid, goal, metadata)

    def test_waiting_answer_keeps_id_grants_and_exact_history_without_duplicate_goal(self):
        original = self.submit(metadata={"kind": "workflow", "projects": ["/owner/approved"], "mode": "auto_plan"})
        def clarify(task, history):
            self.assertEqual(task.id, original.id)
            self.assertEqual(task.goal, "Original goal")
            self.assertEqual(task.input_revision, 0)
            self.assertEqual(history, [])
            return ExecutionOutcome("waiting_input", "Which material?", result={"text": "Which material?"})
        waiting = self.service.tick(clarify, self.owner)
        self.assertEqual(waiting.status, "waiting_input")
        self.assertEqual(self.service.history(self.owner, self.cid), [
            {"role": "user", "content": "Original goal"},
            {"role": "assistant", "content": "Which material?"},
        ])
        resumed = self.service.answer(self.owner, waiting.id, "Use the first material")
        self.assertEqual(resumed.id, waiting.id)
        self.assertEqual(resumed.metadata, original.metadata)
        self.assertEqual(resumed.goal, original.goal)
        def finish(task, history):
            self.assertEqual(task.id, original.id)
            self.assertNotEqual(task.run_id, waiting.run_id)
            self.assertEqual(task.input_text, "Use the first material")
            self.assertEqual(task.input_revision, 1)
            self.assertEqual(task.metadata, original.metadata)
            self.assertEqual([row["content"] for row in history], ["Original goal", "Which material?"])
            return "Finished using the first material"
        completed = self.service.tick(finish, self.owner)
        self.assertEqual(completed.status, "completed")
        self.assertEqual([row["content"] for row in self.service.history(self.owner, self.cid)],
                         ["Original goal", "Which material?", "Use the first material", "Finished using the first material"])
        self.assertEqual(len(self.service.list_tasks(self.owner)), 1)
        with self.store.connection() as conn:
            runs = conn.execute("SELECT id,status FROM assistant_lab.runs WHERE task_id=%s::uuid ORDER BY started_at", (original.id,)).fetchall()
        self.assertEqual([row["status"] for row in runs], ["waiting_input", "completed"])

    def test_cancel_background_executor_stops_before_second_effect_and_marks_intent_unknown(self):
        task = self.submit()
        started, emergency_stop = Event(), Event()
        completed, errors, effects = [], [], []
        def execute(claimed, history):
            self.store.begin_operation(self.owner, claimed.id, claimed.run_id, "run_shell", {"argument_count": 0})
            effects.append("first-started")
            started.set()
            deadline = time.monotonic() + 10
            while not emergency_stop.is_set() and time.monotonic() < deadline:
                checkpoint()
                time.sleep(0.02)
            checkpoint()
            effects.append("second-effect")
            return "Unexpected completion"
        def worker():
            try:
                completed.append(self.service.tick(execute, self.owner))
            except BaseException as error:
                errors.append(type(error).__name__)
        thread = Thread(target=worker, daemon=True)
        thread.start()
        try:
            self.assertTrue(started.wait(5), errors)
            pending = self.service.cancel(self.owner, task.id)
            self.assertEqual(pending.status, "running")
            self.assertIsNotNone(pending.cancel_requested_at)
            thread.join(5)
            self.assertFalse(thread.is_alive(), "Worker did not acknowledge cooperative cancellation")
            self.assertEqual(errors, [])
            self.assertEqual(completed[0].status, "canceled")
            self.assertTrue(completed[0].result["requires_review"])
            self.assertEqual(effects, ["first-started"])
            with self.store.connection() as conn:
                operations = conn.execute("SELECT state FROM assistant_lab.operations WHERE task_id=%s::uuid", (task.id,)).fetchall()
            self.assertEqual([row["state"] for row in operations], ["unknown"])
            self.assertNotIn("Unexpected completion", str(self.service.history(self.owner, self.cid)))
        finally:
            emergency_stop.set()
            thread.join(5)

    def test_loss_of_guard_session_is_interrupted_without_false_generic_failure(self):
        class ObservableStore(PostgresStore):
            @contextmanager
            def run_guard(self, *args, **kwargs):
                with super().run_guard(*args, **kwargs) as guard:
                    self.guard_pid = guard._connection.info.backend_pid
                    yield guard
        store = ObservableStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        # This test kills the session explicitly; startup scheduling under the
        # headless UI/Docker checks must not expire the lease before that point.
        service = AssistantService(store, lease_seconds=15, heartbeat_seconds=0.2)
        task = self.submit()
        effects = []
        def execute(claimed, history):
            with store.connection() as conn:
                self.assertTrue(conn.execute("SELECT pg_terminate_backend(%s) AS stopped", (store.guard_pid,)).fetchone()["stopped"])
            checkpoint()
            effects.append("must-not-run")
            return "False success"
        result = service.tick(execute, self.owner)
        self.assertEqual(result.id, task.id)
        self.assertEqual(result.status, "interrupted")
        self.assertEqual(result.error_code, "worker_lease_lost")
        self.assertEqual(effects, [])
        self.assertNotIn("False success", str(result.result))

    def test_tick_recovers_expired_attempt_then_executes_only_next_queued_task(self):
        lost = self.submit("Lost task")
        claimed = self.store.claim_task(self.owner)
        next_task = self.submit("Next task")
        with self.store.connection() as conn:
            conn.execute("UPDATE assistant_lab.tasks SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s::uuid", (lost.id,))
        class Executor:
            def __init__(self):
                self.recovered, self.executed = [], []
            def recover(self, task):
                self.recovered.append(task.id)
            def __call__(self, task, history):
                self.executed.append(task.id)
                return "Next finished"
        executor = Executor()
        result = self.service.tick(executor, self.owner)
        self.assertEqual(result.id, next_task.id)
        self.assertEqual(result.status, "completed")
        self.assertEqual(executor.recovered, [lost.id])
        self.assertEqual(executor.executed, [next_task.id])
        self.assertEqual(self.store.get_task(self.owner, lost.id).status, "interrupted")
        with self.assertRaises(StorageError):
            self.store.finish_task(self.owner, lost.id, "completed", expected_run_id=claimed.run_id)

    def test_killed_worker_is_recovered_after_real_lease_expiry_without_replaying_effects(self):
        original = self.submit("Task interrupted by process crash")
        next_task = self.submit("Next independent task")
        hidden = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
        allowed = {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "HOME"}
        child_env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
        process = subprocess.Popen([sys.executable, "-c", CRASH_WORKER], stdin=subprocess.PIPE,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                   text=True, encoding="utf-8", env=child_env, **hidden)
        try:
            # Credentials are neither process arguments nor inherited test logs.
            process.stdin.write(json.dumps({"dsn": self.store._database_url, "owner": self.owner}))
            process.stdin.close()
            ready, claimed = False, None
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and process.poll() is None:
                claimed = self.store.get_task(self.owner, original.id)
                if claimed.status == "running":
                    with self.store.connection() as conn:
                        operation = conn.execute("SELECT 1 FROM assistant_lab.operations WHERE task_id=%s::uuid AND state='started'", (original.id,)).fetchone()
                    if operation:
                        ready = True
                        break
                time.sleep(0.05)
            self.assertTrue(ready, "Trusted crash fixture did not enter its first operation")
            process.kill()
            process.wait(timeout=3)
            self.assertEqual(self.store.get_task(self.owner, original.id).status, "running")
            deadline = time.monotonic() + 5
            expired = False
            while time.monotonic() < deadline:
                with self.store.connection() as conn:
                    expired = conn.execute("SELECT lease_expires_at<clock_timestamp() AS expired FROM assistant_lab.tasks WHERE id=%s::uuid", (original.id,)).fetchone()["expired"]
                if expired:
                    break
                time.sleep(0.05)
            self.assertTrue(expired, "Killed worker lease did not expire")
            recovered = self.service.recover(self.owner)
            self.assertEqual([row.id for row in recovered], [original.id])
            self.assertEqual(recovered[0].status, "interrupted")
            self.assertTrue(recovered[0].result["requires_review"])
            with self.store.connection() as conn:
                operations = conn.execute("SELECT state FROM assistant_lab.operations WHERE task_id=%s::uuid", (original.id,)).fetchall()
            self.assertEqual([row["state"] for row in operations], ["unknown"])
            result = self.service.tick(lambda task, history: "Next finished", self.owner)
            self.assertEqual(result.id, next_task.id)
            self.assertEqual(result.status, "completed")
            with self.assertRaises(StorageError):
                self.store.finish_task(self.owner, original.id, "completed", expected_run_id=claimed.run_id)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            process.stderr.close()


if __name__ == "__main__":
    unittest.main()
