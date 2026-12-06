from contextlib import nullcontext
import difflib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from assistant_lab.idle import run_idle
from assistant_lab.idle_patch import OVERDUE_TEST, _git, patch_snapshot
from assistant_lab.idle_profile import PATCH_PATHS, PATCH_TEST
from assistant_lab.sandbox import CommandResult, DockerSandbox, SandboxError
from test_idle import MemoryAttempts


ROOT = Path(__file__).resolve().parents[1]
PROFILE = ROOT / "examples/study-planner-overdue.idle.json"
PLANNER_CLI = "study_planner/__main__.py"
PASS = CommandResult(0, "study-planner-overdue: PASS\n", "")


def fixture_patch(original):
    proposed = original.replace("import argparse\n", "import argparse\nfrom datetime import date\n")
    proposed = proposed.replace("    args = parser.parse_args", '    parser.add_argument("--as-of")\n    args = parser.parse_args')
    proposed = proposed.replace(
        "        selected = apply_view(tasks, load_view(args.catalog, args.view))\n",
        '''        if args.view == "overdue":
            as_of = date.fromisoformat(args.as_of or "")
            if as_of.isoformat() != args.as_of:
                raise ValueError("Expected YYYY-MM-DD")
            open_tasks = apply_view(tasks, {"status": "open", "sort_by": "due", "descending": False})
            selected = [task for task in open_tasks if date.fromisoformat(task["due"]) < as_of]
        else:
            selected = apply_view(tasks, load_view(args.catalog, args.view))
''',
    )
    diff = difflib.unified_diff(original.splitlines(keepends=True), proposed.splitlines(keepends=True),
                                f"a/{PLANNER_CLI}", f"b/{PLANNER_CLI}")
    return f"diff --git a/{PLANNER_CLI} b/{PLANNER_CLI}\n" + "".join(diff)


class FixtureModel:
    def __init__(self, proposal):
        self.proposal = proposal

    def complete(self, messages, tools):
        if messages[-1]["role"] == "tool":
            return {"role": "assistant", "content": "Готово."}
        return {"role": "assistant", "tool_calls": [{"id": "patch", "type": "function",
                                                    "function": {"name": "propose_patch",
                                                                 "arguments": json.dumps({"diff": self.proposal})}}]}


class IdlePatchTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in PATCH_PATHS:
            target = self.root / name
            target.parent.mkdir(exist_ok=True)
            shutil.copyfile(ROOT / name, target)
        source = self.root / PLANNER_CLI
        self.original = source.read_text(encoding="utf-8")
        self.proposal = fixture_patch(self.original)
        self.git("init", "--quiet")
        self.git("-c", "core.autocrlf=false", "add", "--", *PATCH_PATHS)
        self.git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--quiet", "-m", "Build Study Planner baseline")
        source.write_text("# Uncommitted working copy marker\n", encoding="utf-8")
        self.state = MemoryAttempts()
        self.service = Mock()
        self.service.tick.return_value = None
        self.service.store.has_active_tasks.return_value = False
        self.service.store.idle_project.return_value = nullcontext(self.state)
        self.service.store.idle_publication.return_value = nullcontext(True)
        self.bundle = self.root / "runs/study-planner-patches/overdue"

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, stderr=subprocess.PIPE).strip()

    def worker(self, factory=None):
        if factory is None:
            factory = lambda: FixtureModel(self.proposal)
        with patch("assistant_lab.idle.build_service", return_value=(self.service, Mock())):
            return run_idle(self.root, factory, demo=False, max_steps=5, max_calls=3, read_budget=1,
                            secret=None, context_tokens=4096, profile_file=PROFILE, runtime=object())

    def assert_unpublished(self, status, reason):
        attempt = self.state.attempts()["overdue"]
        self.assertEqual((attempt.status, attempt.reason), (status, reason))
        self.assertIsNone(attempt.checkpoint)
        self.assertEqual(attempt.artifacts, {})
        self.assertFalse(any(self.bundle.parent.iterdir()))
        return attempt

    def assert_published(self):
        attempt = self.state.attempts()["overdue"]
        self.assertEqual((attempt.status, attempt.reason), ("completed", None))
        self.assertEqual(attempt.base_commit, self.git("rev-parse", "HEAD").decode())
        self.assertEqual((self.bundle / "change.patch").read_bytes(), self.proposal.encode())
        self.assertTrue((self.bundle / "report.md").is_file())
        self.assertEqual((self.root / PLANNER_CLI).read_text(encoding="utf-8"),
                         "# Uncommitted working copy marker\n")
        self.assertEqual(self.git("diff", "--cached", "--name-only"), b"")
        model = Mock(side_effect=AssertionError)
        self.assertEqual(self.worker(model), 0)
        model.assert_not_called()
        log = (self.root / "runs" / f"{attempt.run_id}.jsonl").read_text(encoding="utf-8")
        self.assertEqual([json.loads(line)["event"] for line in log.splitlines()].count("idle_published"), 1)

    def test_worker_stages_committed_source_and_publishes_only_after_fixed_tests(self):
        def verify(executor, command, script):
            self.assertFalse(self.bundle.exists())
            self.assertEqual(command, list(PATCH_TEST))
            self.assertEqual(script, OVERDUE_TEST)
            snapshot = executor.manager.load(executor.task_id)
            self.assertEqual(snapshot.mode, "read")
            self.assertEqual((snapshot.source / PLANNER_CLI).read_text(encoding="utf-8"), self.original)
            self.assertIn("args.view == \"overdue\"", (snapshot.work / PLANNER_CLI).read_text(encoding="utf-8"))
            return PASS

        with patch.object(DockerSandbox, "execute", autospec=True, side_effect=verify) as docker:
            self.assertEqual(self.worker(), 0)
            docker.assert_called_once()
        self.assert_published()

    def test_model_failure_and_refusal_do_not_publish(self):
        for response, reason in [(OSError, "model_failed"), (None, "missing_proposal")]:
            with self.subTest(reason=reason):
                mock = Mock()
                if response is None:
                    mock.complete.return_value = {"role": "assistant", "content": "Не могу выполнить задачу."}
                else:
                    mock.complete.side_effect = response
                with patch.object(DockerSandbox, "execute") as docker:
                    self.assertEqual(self.worker(lambda: mock), 1)
                    docker.assert_not_called()
                self.assert_unpublished("failed", reason)

    def test_out_of_scope_paths_do_not_reach_docker(self):
        for invalid in ("README.md", "../escape.py", "study_planner/roadmap.py"):
            with self.subTest(path=invalid):
                proposal = self.proposal.replace(PLANNER_CLI, invalid)
                with patch.object(DockerSandbox, "execute") as docker:
                    self.assertEqual(self.worker(lambda: FixtureModel(proposal)), 1)
                    docker.assert_not_called()
                self.assert_unpublished("failed", "path_not_allowed")

    def test_interrupt_before_tests_resumes_the_same_attempt(self):
        def interrupt_after_apply(directory, *args, data=None):
            result = _git(directory, *args, data=data)
            if args == ("apply", "--whitespace=error", "-"):
                raise KeyboardInterrupt
            return result

        with patch("assistant_lab.idle_patch._git", side_effect=interrupt_after_apply), \
                patch.object(DockerSandbox, "execute") as docker:
            self.assertEqual(self.worker(), 1)
            docker.assert_not_called()
        before = self.assert_unpublished("paused", "interrupted")
        with patch.object(DockerSandbox, "execute", return_value=PASS):
            self.assertEqual(self.worker(), 0)
        after = self.state.attempts()["overdue"]
        self.assertEqual((after.task_id, after.attempt, after.run_id), (before.task_id, before.attempt, before.run_id))
        self.assert_published()

    def test_owner_at_publication_reuses_validated_diff(self):
        self.service.store.idle_publication.return_value = nullcontext(False)
        with patch.object(DockerSandbox, "execute", return_value=PASS):
            self.assertEqual(self.worker(), 0)
        before = self.state.attempts()["overdue"]
        self.assertEqual((before.status, before.reason), ("paused", "owner_priority"))
        self.assertIn("bundle_digest", before.checkpoint)
        self.assertFalse(self.bundle.exists())

        self.service.store.idle_publication.return_value = nullcontext(True)
        model = Mock(side_effect=AssertionError)
        with patch.object(DockerSandbox, "execute", return_value=PASS) as docker:
            self.assertEqual(self.worker(model), 0)
            docker.assert_called_once()
        model.assert_not_called()
        after = self.state.attempts()["overdue"]
        self.assertEqual((after.task_id, after.attempt, after.run_id), (before.task_id, before.attempt, before.run_id))
        self.assert_published()

    def test_failed_or_unavailable_sandbox_never_publishes(self):
        for result, reason in [(CommandResult(1, "", ""), "tests_failed"), (None, "sandbox_unavailable")]:
            with self.subTest(reason=reason), patch.object(DockerSandbox, "execute", return_value=result,
                                                           side_effect=None if result else SandboxError):
                self.assertEqual(self.worker(), 1)
                self.assert_unpublished("failed", reason)

    def test_fixed_checks_accept_strict_date_and_catch_inclusive_boundary(self):
        base = self.git("rev-parse", "HEAD").decode()
        # This is the handwritten test fixture, independent of the worker's
        # Docker-only candidate execution and publication path.
        for change, expected in [(self.proposal, 0), (self.proposal.replace(" < as_of", " <= as_of"), 1)]:
            with patch_snapshot(self.root, base) as (snapshot, _):
                applied = _git(snapshot.work, "apply", "-", data=change.encode("utf-8"))
                self.assertEqual(applied.returncode, 0, applied.stderr)
                result = subprocess.run([sys.executable, *PATCH_TEST[1:]], cwd=snapshot.work, input=OVERDUE_TEST,
                                        capture_output=True, timeout=30)
                self.assertEqual(result.returncode, expected, result.stderr)

    @unittest.skipUnless(os.environ.get("ASSISTANT_SANDBOX_DOCKER_TESTS") == "1", "requires local Linux Docker image")
    def test_fixture_model_and_real_docker(self):
        self.assertEqual(self.worker(), 0)
        self.assert_published()
