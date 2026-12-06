import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from assistant_lab.intime_tools import IntimeTools
from assistant_lab.tool_registry import ToolRegistry


class IntimeTests(unittest.TestCase):
    def setUp(self):
        tools = IntimeTools()
        self.registry = ToolRegistry(tools)
        self.get = self.enterContext(patch.object(tools, "_get"))

    def test_directories(self):
        for kind in ("faculties", "buildings", "professors", "groups"):
            args = {"kind": kind, "search": "тЕсТ", "offset": 30}
            key = "fullName" if kind == "professors" else "name"
            self.get.return_value = [{"id": i, key: "Тест"} for i in range(31)]
            if kind == "groups":
                args["faculty_id"] = "123"
            result = self.registry.execute("intime_lookup", args)
            self.assertEqual(result["items"], [{"id": 30, "name": "Тест"}])
            self.assertIsNone(result["next_offset"])
            self.get.assert_called_with("faculties/123/groups" if kind == "groups" else kind)

    def test_schedule_routes_and_local_time(self):
        self.get.return_value = {"grid": [{"date": "2026-12-06", "lessons": [
            {"type": "EMPTY"}, {"type": "LESSON", "starts": 6300, "ends": 12000, "title": "Практика"}]}]}
        for kind in ("group", "professor", "audience"):
            result = self.registry.execute("intime_schedule", {"kind": kind, "id": "123", "date_from": "2026-12-06"})
            self.get.assert_called_with(f"schedule/{kind}?id=123&dateFrom=2026-12-06&dateTo=2026-12-12")
            lesson, = result["days"][0]["lessons"]
            self.assertEqual((lesson["start"], lesson["end"]), ("08:45", "10:20"))

    def test_group_by_number_and_faculty_alias(self):
        directories = {
            "faculties": [{"id": "a", "name": 'Научно-образовательный центр "Высшая ИТ школа"'},
                          {"id": "b", "name": "Другой факультет"}],
            "faculties/a/groups": [{"id": "g", "name": "972301"}],
            "faculties/b/groups": [{"id": "g2", "name": "972301"}],
            "schedule/group?id=g&dateFrom=2026-12-06&dateTo=2026-12-12": {"grid": []},
        }
        self.get.side_effect = directories.__getitem__
        args = {"group": "972301", "date_from": "2026-12-06"}
        found = self.registry.execute("intime_group_schedule", {**args, "faculty": "ХИТс"})
        self.assertEqual(found["group"], "972301")
        self.assertTrue(found["ok"])
        self.assertNotIn("faculties/b/groups", [call.args[0] for call in self.get.call_args_list])
        ambiguous = self.registry.execute("intime_group_schedule", args)
        self.assertEqual(ambiguous["error"], "ambiguous_group")
        self.assertEqual(len(ambiguous["candidates"]), 2)
        self.assertEqual(self.registry.execute("intime_group_schedule", {"group": "999"})["error"], "group_not_found")

    def test_invalid_arguments_and_upstream_errors(self):
        for args in ({"kind": "groups"}, {"kind": "groups", "faculty_id": "../x"}):
            self.assertFalse(self.registry.execute("intime_lookup", args)["ok"])
        args = {"kind": "group", "id": "1", "date_from": "2026-02-30"}
        self.assertFalse(self.registry.execute("intime_schedule", args)["ok"])
        self.get.assert_not_called()
        self.get.side_effect = HTTPError("", 503, "", {}, None)
        self.assertEqual(self.registry.execute("intime_lookup", {"kind": "faculties"})["status"], 503)
