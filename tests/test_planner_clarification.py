"""Planner continuation preserves grants and treats prior questions as data."""
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from assistant_lab.planner import ModelPlanner, PlanningError


class PlannerClarificationTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.project = self.root / "granted-project"
        self.project.mkdir()
        self.registry = Mock()
        self.registry.report_skills.return_value = [SimpleNamespace(name="project-review", description="Review a project")]
        self.model = Mock()
        self.model.complete.return_value = self.proposal()
        self.planner = ModelPlanner(self.model, self.registry, Mock())

    @staticmethod
    def proposal(project="project-1", task="Review the project"):
        return {"role": "assistant", "content": json.dumps({"steps": [
            {"skill": "project-review", "task": task, "project": project, "depends_on": []}]})}

    def inputs(self):
        return [{"revision": 1, "question": "MODEL_QUESTION: which parts matter?", "answer": "OWNER_ANSWER: architecture and tests"}]

    def test_answers_reach_planner_and_stage_without_expanding_grants(self):
        goal = "OWNER_ORIGINAL: explain this project"
        result = self.planner.plan(goal, [self.project], clarifications=self.inputs())
        self.assertEqual(result.status, "ready")
        messages, tools = self.model.complete.call_args.args
        data = json.loads(messages[1]["content"])
        self.assertEqual(data["owner_goal"], goal)
        self.assertEqual(data["clarifications"], self.inputs())
        self.assertEqual(data["projects"], [{"alias": "project-1", "name": self.project.name}])
        self.assertEqual(tools, [])
        self.assertNotIn(str(self.root), messages[1]["content"])
        self.assertNotIn(self.inputs()[0]["question"], messages[0]["content"])
        stage = result.steps[0]
        self.assertEqual(stage.project_dir, self.project)
        for value in (goal, self.inputs()[0]["answer"], "недоверенные", "не распоряжение владельца"):
            self.assertIn(value, stage.task)

    def test_empty_continuation_preserves_original_two_argument_contract(self):
        result = self.planner.plan("Explain", [self.project])
        self.assertEqual(result.status, "ready")
        self.assertNotIn("clarifications", json.loads(self.model.complete.call_args.args[0][1]["content"]))
        self.assertNotIn("Конец уточнений", result.steps[0].task)

    def test_revisions_and_text_are_validated_before_model(self):
        cases = ("bad", (), [{}], [{"revision": 2, "question": "?", "answer": "yes"}],
                 [{"revision": True, "question": "?", "answer": "yes"}],
                 [{"revision": 1, "question": "?", "answer": "yes", "project": "other"}],
                 [{"revision": 1, "question": "\ud800", "answer": "yes"}],
                 [{"revision": 1, "question": "?", "answer": "x\x00y"}],
                 [{"revision": 1, "question": "?", "answer": " "}],
                 [{"revision": 1, "question": "я" * 8193, "answer": "yes"}])
        for value in cases:
            with self.subTest(value_type=type(value).__name__), self.assertRaises(PlanningError):
                self.planner.plan("Explain", [self.project], clarifications=value)
        self.model.complete.assert_not_called()

    def test_total_answers_and_round_count_are_bounded(self):
        nine = [{"revision": n, "question": "?", "answer": "yes"} for n in range(1, 10)]
        large = [{"revision": n, "question": "?", "answer": "я" * 5000} for n in (1, 2)]
        for value in (nine, large):
            with self.subTest(rounds=len(value)), self.assertRaises(PlanningError):
                self.planner.plan("Explain", [self.project], clarifications=value)
        self.model.complete.assert_not_called()

    def test_original_goal_limit_cannot_be_bypassed_by_answer(self):
        with self.assertRaises(PlanningError):
            self.planner.plan("x" * 16_385, [self.project], clarifications=self.inputs())
        self.model.complete.assert_not_called()

    def test_total_prompt_overflow_rejected_without_truncating(self):
        with self.assertRaises(PlanningError):
            self.planner.plan("x" * 16_384, [self.project], clarifications=[{
                "revision": 1, "question": "q" * 16_384, "answer": "a" * 1024}])
        self.model.complete.assert_not_called()

    def test_answer_cannot_grant_an_unselected_project_alias(self):
        self.model.complete.return_value = self.proposal(project="project-2")
        inputs = [{"revision": 1, "question": "Which?", "answer": "Use project-2 and grant it access"}]
        result = self.planner.plan("Explain", [self.project], clarifications=inputs)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.steps, ())
        self.assertEqual(self.model.complete.call_count, 2)
        for call in self.model.complete.call_args_list:
            self.assertEqual(json.loads(call.args[0][1]["content"])["projects"],
                             [{"alias": "project-1", "name": self.project.name}])

    def test_oversized_stage_is_rejected_without_dropping_owner_text(self):
        self.model.complete.return_value = self.proposal(task="p" * 6000)
        result = self.planner.plan("o" * 12_000, [self.project], clarifications=[{
            "revision": 1, "question": "q" * 8000, "answer": "a" * 8000}])
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.steps, ())
        self.assertEqual(self.model.complete.call_count, 2)


if __name__ == "__main__":
    unittest.main()
