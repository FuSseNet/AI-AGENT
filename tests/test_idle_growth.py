"""Exercise discovery, durable queuing and execution of a new background goal."""

from contextlib import nullcontext
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

from assistant_lab.idle import PATCH_FILES, _bundle_digest, _cycle, run_idle
from assistant_lab.idle_growth import GrowthTools
from assistant_lab.idle_profile import load_idle_profile
from assistant_lab.providers import DemoModel
from assistant_lab.service import AssistantService
from assistant_lab.storage import PostgresStore
from assistant_lab.task_queue import TaskQueue
from study_planner import load_view


SOURCE_PATH = "study_planner/__init__.py"
TARGET = "open-by-title"
RULE = {"status": "open", "sort_by": "title", "descending": False}
PROPOSAL = {"target": TARGET, "description": "Показать открытые задания по алфавиту.",
            "source_path": SOURCE_PATH, "finding": "В планировщике можно сортировать открытые задания по названию.",
            "expected_titles": ["А", "В", "Г"]}


class GrowthModel(DemoModel):
    def complete(self, messages, tools):
        previous = messages[-1]
        if previous["role"] != "tool":
            tool = tools[0]["function"]["name"]
            return self._call(tool, tool)
        if previous["tool_call_id"] == "inspect_project":
            self.context = json.loads(previous["content"])
            return self._call("goal", "propose_growth_goal", **PROPOSAL)
        if previous["tool_call_id"] == "list_work":
            self.goal = json.loads(previous["content"])["tasks"][0]
            return self._call("rule", "propose_view", name=self.goal["name"], **RULE)
        return {"role": "assistant", "content": "Готово."}


class GrowthToolsTests(unittest.TestCase):
    def test_requires_source_and_rejects_equivalent_or_impossible_goals(self):
        with TemporaryDirectory() as directory:
            tools = GrowthTools({SOURCE_PATH: {"text": "def apply_view(tasks, rule): ..."}}, (), Path(directory))
            self.assertFalse(tools.execute("propose_growth_goal", PROPOSAL)["ok"])
            self.assertTrue(tools.execute("inspect_project", {})["ok"])
            for change in ({"source_path": ".env"}, {"target": "../other"}, {"target": "upcoming"},
                           {"expected_titles": ["В", "Г", "А"]}, {"expected_titles": ["Нет такого задания"]}):
                self.assertFalse(tools.execute("propose_growth_goal", PROPOSAL | change)["ok"], change)
            self.assertTrue(tools.execute("propose_growth_goal", PROPOSAL)["ok"])
            self.assertEqual(tools.proposal.expected_titles, ("А", "В", "Г"))


@unittest.skipUnless(os.environ.get("ASSISTANT_TEST_DATABASE_URL"), "Needs disposable PostgreSQL")
class BackgroundGrowthTests(unittest.TestCase):
    def setUp(self):
        self.store = PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"])
        self.store.initialize_schema()
        self.service = AssistantService(self.store)
        self.owner = f"growth-test-{uuid4()}"
        self.addCleanup(self.clean)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        source_root = Path(__file__).resolve().parents[1]
        for path in (SOURCE_PATH, "study_planner/__main__.py"):
            tracked_file = self.root / path
            tracked_file.parent.mkdir(parents=True, exist_ok=True)
            tracked_file.write_bytes((source_root / path).read_bytes())
        for args in (("init", "-q"), ("add", "--", "study_planner"),
                     ("-c", "user.name=Tests", "-c", "user.email=tests@example.invalid", "commit", "-qm", "Fixture")):
            subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True)
        self.profile = load_idle_profile(None, demo=False)
        self.catalog = self.root / self.profile.catalog
        for target, rule in {
            "upcoming": {"status": "open", "sort_by": "due", "descending": False},
            "completed": {"status": "done", "sort_by": "due", "descending": True},
            "by-subject": {"status": "all", "sort_by": "subject", "descending": False},
        }.items():
            bundle = self.catalog / target
            bundle.mkdir(parents=True)
            (bundle / "view.json").write_text(json.dumps(rule), encoding="utf-8")
            (bundle / "report.md").write_text(target, encoding="utf-8")
        self.options = dict(demo=False, max_steps=6, max_calls=5, read_budget=4096, secret=None, context_tokens=4096)

    def clean(self):
        with self.store.connection() as conn:
            conn.execute("DELETE FROM assistant_lab.idle_growth_scans WHERE owner_id=%s", (self.owner,))
            conn.execute("DELETE FROM assistant_lab.idle_tasks WHERE owner_id=%s", (self.owner,))

    def cycle(self, factory):
        return _cycle(TaskQueue(self.root), self.root / "runs", self.catalog, factory, profile=self.profile,
                      service=self.service, executor=Mock(), owner_id=self.owner, discover=True, **self.options)

    def test_exhausted_plan_queues_then_restarted_worker_runs_goal_without_duplicates(self):
        (self.root / SOURCE_PATH).write_text("uncommitted source marker", encoding="utf-8")
        (self.root / ".env").write_text("excluded test marker", encoding="utf-8")
        analysis = GrowthModel()
        self.assertEqual(self.cycle(lambda: analysis), "growth_queued")
        self.assertIn("apply_view", analysis.context["sources"][SOURCE_PATH]["text"])
        self.assertNotIn("uncommitted source marker", analysis.context["sources"][SOURCE_PATH]["text"])
        self.assertNotIn(".env", analysis.context["sources"])
        first, = self.store.dashboard(self.owner)
        self.assertEqual((first["kind"], first["status"], first["attempt"]), ("idle", "queued", None))
        self.assertFalse((self.catalog / TARGET).exists())
        with self.store.idle_project(self.owner, self.profile.id) as state:
            goal, = state.growth_goals()
        self.assertEqual((goal.target, goal.source_path, goal.expected_titles), (TARGET, SOURCE_PATH, ("А", "В", "Г")))

        rebuilt = AssistantService(PostgresStore(os.environ["ASSISTANT_TEST_DATABASE_URL"]))
        model = GrowthModel()
        with patch("assistant_lab.idle.build_service", return_value=(rebuilt, Mock())):
            self.assertEqual(run_idle(self.root, lambda: model, runtime=object(), owner_id=self.owner, **self.options), 0)
        self.assertIn("А, В, Г", model.goal["goal"])
        self.assertEqual(load_view(self.catalog, TARGET), RULE)
        self.assertIn(PROPOSAL["finding"], (self.catalog / TARGET / "report.md").read_text(encoding="utf-8"))
        completed, = self.store.dashboard(self.owner)
        self.assertEqual((completed["id"], completed["status"], completed["attempt"]), (first["id"], "completed", 1))
        self.assertEqual(self.cycle(GrowthModel), "waiting_growth")
        self.assertEqual(self.cycle(Mock(side_effect=AssertionError("analysis cooldown"))), "waiting_growth")
        self.assertEqual(self.store.dashboard(self.owner), [completed])

    def test_continuous_worker_keeps_polling_after_exhausting_known_goals(self):
        with patch("assistant_lab.idle.build_service", return_value=(self.service, Mock())), \
             patch("assistant_lab.idle.time.sleep", side_effect=[None, KeyboardInterrupt]) as sleep:
            with self.assertRaises(KeyboardInterrupt):
                run_idle(self.root, GrowthModel, runtime=object(), owner_id=self.owner, interval=3, **self.options)
        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(self.store.dashboard(self.owner)[0]["status"], "completed")

    def test_owner_gate_defers_goal_publication(self):
        with patch.object(self.store, "idle_publication", return_value=nullcontext(False)):
            self.assertEqual(self.cycle(GrowthModel), "waiting_growth")
        self.assertEqual(self.store.dashboard(self.owner), [])
        self.assertEqual(self.cycle(GrowthModel), "growth_queued")

    def test_analysis_continues_after_configured_python_patch_is_complete(self):
        profile_path = Path(__file__).resolve().parents[1] / "examples/study-planner-overdue.idle.json"
        self.profile = load_idle_profile(profile_path, demo=False)
        self.catalog = self.root / self.profile.catalog
        overdue = self.catalog / "overdue"
        overdue.mkdir(parents=True)
        (overdue / "change.patch").write_text("stored patch fixture", encoding="utf-8")
        (overdue / "report.md").write_text("stored patch report", encoding="utf-8")
        offline_goal, = self.profile.goals
        with self.store.idle_project(self.owner, self.profile.id) as state:
            existing = state.start(offline_goal.target, offline_goal.description, offline_goal.acceptance,
                                   self.profile.revision(self.root), self.profile.identity(self.root), uuid4().hex)
            state.save(existing, status="completed", checkpoint={"bundle_digest": _bundle_digest(overdue, PATCH_FILES)})
        self.assertEqual(self.cycle(GrowthModel), "growth_queued")
        self.assertEqual(self.cycle(GrowthModel), "published")
        self.assertEqual(load_view(self.catalog, TARGET), RULE)
        self.assertEqual((overdue / "change.patch").read_text(encoding="utf-8"), "stored patch fixture")
