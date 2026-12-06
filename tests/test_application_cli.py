"""Submission authority/routing at the persistent CLI; no DB or model needed."""
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
import io
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from assistant_lab.application_cli import main
from assistant_lab.storage import Task


class ApplicationSubmissionTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.projects = [self.root / f"project-{n}" for n in range(5)]
        for path in self.projects:
            path.mkdir()
        self.service = Mock()
        self.executor = Mock()
        self.conversation = str(uuid4())

        def submit(owner, conversation, goal, metadata):
            now = datetime.now(timezone.utc)
            return Task(str(uuid4()), owner, conversation, goal, "queued", None,
                        metadata, None, None, now, now)
        self.service.submit.side_effect = submit

    def invoke(self, options, goal="Опиши выбранные проекты."):
        self.service.submit.reset_mock()
        out, err = io.StringIO(), io.StringIO()
        args = ["--root", str(self.root), "--owner", "owner-a", "submit", self.conversation, goal, *options]
        with patch("assistant_lab.application_cli.RuntimeConfig.read", return_value=SimpleNamespace(root=self.root)), \
                patch("assistant_lab.application_cli.build_service", return_value=(self.service, self.executor)), \
                patch("assistant_lab.application_cli.load_env", return_value={"ASSISTANT_DATABASE_URL": "postgresql://unused"}), \
                patch("assistant_lab.application_cli.PostgresStore", return_value=self.service.store), \
                patch("assistant_lab.application_cli.AssistantService", return_value=self.service), \
                redirect_stdout(out), redirect_stderr(err):
            try:
                status = main(args)
            except SystemExit as stopped:
                status = stopped.code
        return status, out.getvalue(), err.getvalue()

    def grants(self, count):
        return [item for path in self.projects[:count] for item in ("--project", str(path))]

    def test_auto_plan_queues_exact_explicit_roots_without_executing_model(self):
        code, out, _ = self.invoke(["--auto-plan", *self.grants(2)])
        self.assertEqual(code, 0)
        task = json.loads(out)
        self.assertEqual(task["metadata"], {"kind": "workflow", "mode": "auto_plan",
                                            "projects": [str(p) for p in self.projects[:2]]})
        self.assertEqual(task["status"], "queued")
        self.assertEqual(self.service.submit.call_args.args[:2], ("owner-a", self.conversation))
        self.executor.assert_not_called()
        self.service.tick.assert_not_called()

    def test_fixed_comparison_is_queued_and_single_review_keeps_old_routing(self):
        code, out, _ = self.invoke(["--compare-projects", *self.grants(2)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["metadata"]["mode"], "compare_projects")
        code, out, _ = self.invoke(self.grants(1))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["metadata"], {"kind": "review", "project": str(self.projects[0])})

    def test_bad_root_counts_duplicates_and_missing_roots_do_not_submit(self):
        cases = [["--auto-plan"], ["--compare-projects", *self.grants(1)],
                 self.grants(2), ["--auto-plan", *self.grants(5)],
                 ["--auto-plan", "--project", str(self.projects[0]), "--project", str(self.projects[0])],
                 ["--auto-plan", "--project", str(self.root / "missing")]]
        for options in cases:
            with self.subTest(options=options):
                code, _, _ = self.invoke(options)
                self.assertEqual(code, 2)
                self.service.submit.assert_not_called()

    def test_incompatible_modes_and_mixed_project_permissions_do_not_submit(self):
        cases = [["--auto-plan", "--remember", *self.grants(1)],
                 ["--compare-projects", "--auto-plan", *self.grants(2)],
                 ["--remember", *self.grants(1)], ["--recall", *self.grants(1)],
                 ["--snapshot", "ungranted-copy", *self.grants(1)]]
        for options in cases:
            with self.subTest(options=options):
                code, _, _ = self.invoke(options)
                self.assertEqual(code, 2)
                self.service.submit.assert_not_called()

    def test_auto_plan_goal_limit_is_rejected_before_queue(self):
        code, _, _ = self.invoke(["--auto-plan", *self.grants(1)], goal="X" * 16385)
        self.assertEqual(code, 2)
        self.service.submit.assert_not_called()

    def test_chat_and_explicit_memory_modes_remain_available(self):
        for options, kind in [([], "chat"), (["--remember"], "memory_add"), (["--recall"], "memory_find")]:
            with self.subTest(kind=kind):
                code, out, _ = self.invoke(options)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["metadata"], {"kind": kind})

    def test_submit_needs_only_storage_profile_without_model_or_tracing_setup(self):
        out = io.StringIO()
        with patch("assistant_lab.application_cli.load_env", return_value={"ASSISTANT_DATABASE_URL": "postgresql://unused"}), \
                patch("assistant_lab.application_cli.PostgresStore", return_value=self.service.store), \
                patch("assistant_lab.application_cli.AssistantService", return_value=self.service), \
                patch("assistant_lab.application_cli.RuntimeConfig.read") as runtime, \
                patch("assistant_lab.application_cli.build_service") as build, redirect_stdout(out):
            code = main(["--root", str(self.root), "submit", self.conversation, "Hello"])
        self.assertEqual(code, 0)
        runtime.assert_not_called()
        build.assert_not_called()
        self.service.tick.assert_not_called()


class WorkerCommandTests(unittest.TestCase):
    def test_loop_uses_same_executor_and_flushes_on_interrupt(self):
        service, executor = Mock(), Mock()
        service.tick.side_effect = [object(), None, KeyboardInterrupt()]
        with patch("assistant_lab.application_cli.RuntimeConfig.read", return_value=object()), \
                patch("assistant_lab.application_cli.build_service", return_value=(service, executor)), \
                patch("assistant_lab.application_cli.time.sleep") as sleep:
            code = main(["--owner", "owner-a", "worker", "--loop"])
        self.assertEqual(code, 130)
        self.assertEqual(service.tick.call_count, 3)
        service.tick.assert_called_with(executor, owner_id="owner-a")
        sleep.assert_called_once_with(1)
        executor.tracing.force_flush.assert_called_once_with()

    def test_once_keeps_idle_output_and_flush(self):
        service, executor = Mock(), Mock()
        service.tick.return_value = None
        out = io.StringIO()
        with patch("assistant_lab.application_cli.RuntimeConfig.read", return_value=object()), \
                patch("assistant_lab.application_cli.build_service", return_value=(service, executor)), \
                redirect_stdout(out):
            code = main(["worker", "--once"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue()), {"status": "idle"})
        service.tick.assert_called_once_with(executor, owner_id="local-owner")
        executor.tracing.force_flush.assert_called_once_with()


class IdleSummaryCommandTests(unittest.TestCase):
    def test_multiple_profiles_repeat_and_empty_without_model(self):
        completed_at = datetime(2026, 12, 6, 15, 52, tzinfo=timezone.utc)
        rows = [
            {"project": "profile-a", "target": "upcoming", "goal": "<Проверить> сроки",
             "attempt": 2, "run_id": "view-run", "base_commit": "view-base", "updated_at": completed_at,
             "artifacts": {"report": "views/upcoming/report.md", "view": "views/upcoming/view.json"}},
            {"project": "profile-b", "target": "overdue", "goal": "Проверить патч",
             "attempt": 1, "run_id": "patch-run", "base_commit": "patch-base", "updated_at": completed_at,
             "artifacts": {"report": "patches/overdue/report.md", "patch": "patches/overdue/change.patch"}},
        ]
        store = Mock()
        store.idle_results.side_effect = [rows, rows, rows[1:], []]

        def invoke(*options):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(main(["--owner", "owner-a", "idle-summary", *options]), 0)
            return out.getvalue()

        with patch("assistant_lab.application_cli.PostgresStore", return_value=store), \
                patch("assistant_lab.application_cli.load_env", return_value={}), \
                patch("assistant_lab.application_cli.build_service") as build:
            report = invoke()
            self.assertEqual(report, invoke())
            filtered = invoke("--project", "profile-b")
            empty = invoke("--project", "missing")

        for expected in ("## profile-a", "## profile-b", "Попытка: 2", "view-run", "patch-base",
                         "views/upcoming/view.json", "patches/overdue/change.patch", "Завершено задач: 2"):
            self.assertIn(expected, report)
        self.assertIn(r"\<Проверить\>", report)
        self.assertNotIn("profile-a", filtered)
        self.assertIn("profile-b", filtered)
        self.assertIn("Завершённых фоновых задач по выбранным параметрам нет.", empty)
        self.assertEqual([call.args for call in store.idle_results.call_args_list],
                         [("owner-a", None), ("owner-a", None), ("owner-a", "profile-b"), ("owner-a", "missing")])
        build.assert_not_called()


if __name__ == "__main__":
    unittest.main()
