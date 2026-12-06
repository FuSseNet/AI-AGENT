"""Offline Calendar API contracts: no Google, model, database or browser calls."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from assistant_lab.calendar_tools import CalendarTools
from assistant_lab.gateway import BudgetExceeded
from assistant_lab.task_control import ExecutionControl, TaskStopped


TOKEN = "fixture-calendar-access-token"
START = (datetime.now(timezone.utc) + timedelta(days=5)).replace(microsecond=0)
END = START + timedelta(hours=1)


def event(**changes):
    return {"id": "event12345", "summary": "Подготовка <b>к защите</b>",
            "start": {"dateTime": START.isoformat()}, "end": {"dateTime": END.isoformat()},
            "description": "Описание", "etag": '"version-one"', "organizer": {"self": True}, **changes}


def reply(payload=None, status=200):
    response = Mock()
    response.status = status
    response.headers = {"Content-Type": "application/json; charset=utf-8"}
    response.read.return_value = b"" if payload is None else json.dumps(payload).encode()
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    return response


class CalendarToolTests(unittest.TestCase):
    def setUp(self):
        self.network = patch("assistant_lab.calendar_tools.build_opener")
        self.factory = self.network.start()
        self.addCleanup(self.network.stop)
        self.opener = self.factory.return_value
        self.connection = Mock()
        self.connection.access_token.return_value = TOKEN
        self.tools = CalendarTools(self.connection, task_id="task", run_id="run")

    def list_args(self):
        return {"start": START.isoformat(), "end": END.isoformat()}

    def test_list_uses_owner_token_fixed_endpoint_and_bounded_ordered_window(self):
        self.opener.open.return_value = reply({"items": [event()], "nextPageToken": "more"})
        result = self.tools.execute("list_calendar_events", self.list_args())
        request = self.opener.open.call_args.args[0]
        self.assertEqual(urlsplit(request.full_url).netloc, "www.googleapis.com")
        self.assertEqual(urlsplit(request.full_url).path, "/calendar/v3/calendars/primary/events")
        query = parse_qs(urlsplit(request.full_url).query)
        self.assertEqual(query["singleEvents"], ["true"])
        self.assertEqual(query["maxResults"], ["11"])
        self.assertEqual(request.get_header("Authorization"), "Bearer " + TOKEN)
        self.assertNotIn(TOKEN, request.full_url)
        self.assertTrue(result["partial"])
        self.assertEqual(result["events"][0]["title"], "Подготовка к защите")
        self.assertNotIn(TOKEN, json.dumps(result))
        proxy, redirects = self.factory.call_args.args
        self.assertEqual(proxy.proxies, {})
        self.assertIsNone(redirects.redirect_request(None, None, 302, "", {}, "http://localhost/"))

    def test_validation_prevents_auth_or_network_for_ungranted_args_and_bad_dates(self):
        cases = [("create_calendar_event", {"title": "x", **self.list_args(), "attendees": []}),
                 ("list_calendar_events", {**self.list_args(), "calendar_id": "other"}),
                 ("list_calendar_events", {**self.list_args(), "limit": True}),
                 ("list_calendar_events", {"start": START.isoformat(), "end": (START + timedelta(days=91)).isoformat()}),
                 ("create_calendar_event", {"title": "x", "start": "2000-01-01T10:00", "end": "2000-01-01T11:00"}),
                 ("update_calendar_event", {"event_id": "event12345"}),
                 ("delete_calendar_event", {"event_id": "../../private"})]
        for name, args in cases:
            with self.subTest(name=name, args=args):
                self.assertEqual(self.tools.execute(name, args)["error"], "invalid_arguments")
        self.connection.access_token.assert_not_called()
        self.opener.open.assert_not_called()

    def test_missing_connection_returns_tui_action_without_tokens(self):
        error = RuntimeError("PRIVATE_TOKEN")
        error.code = "calendar_connection_required"
        self.connection.access_token.side_effect = error
        result = self.tools.execute("list_calendar_events", self.list_args())
        self.assertEqual(result["error"], "calendar_connection_required")
        self.assertTrue(result["connection_required"])
        self.assertIn("TUI", result["message"])
        self.assertNotIn("PRIVATE_TOKEN", json.dumps(result))
        self.opener.open.assert_not_called()

    def test_create_sends_no_invites_and_uses_unique_request_ids(self):
        created = []
        def complete(request, **_):
            body = json.loads(request.data)
            created.append(body["id"])
            self.assertRegex(body["id"], r"^[0-9a-f]{64}$")
            self.assertNotIn("attendees", body)
            self.assertEqual(body["visibility"], "private")
            self.assertEqual(parse_qs(urlsplit(request.full_url).query)["sendUpdates"], ["none"])
            self.assertEqual(body["start"]["dateTime"][-6:], "+07:00")
            return reply(event(id=body["id"]))
        self.opener.open.side_effect = complete
        for _ in range(2):
            result = self.tools.execute("create_calendar_event", {"title": "Подготовка", "start": "2099-01-01T18:00", "end": "2099-01-01T19:00"})
            self.assertTrue(result["ok"])
        self.assertNotEqual(created[0], created[1])

    def test_update_and_delete_use_latest_etag_without_repeating_authorization(self):
        self.opener.open.side_effect = [reply(event()), reply(event(summary="Новое название"))]
        result = self.tools.execute("update_calendar_event", {"event_id": "event12345", "title": "Новое название"})
        self.assertTrue(result["ok"])
        read, write = [call.args[0] for call in self.opener.open.call_args_list]
        self.assertEqual((read.method, write.method), ("GET", "PATCH"))
        self.assertEqual(write.get_header("If-match"), '"version-one"')
        self.connection.access_token.assert_called_once()
        self.opener.open.reset_mock()
        self.opener.open.side_effect = [reply(event()), reply(status=204)]
        self.assertTrue(self.tools.execute("delete_calendar_event", {"event_id": "event12345"})["deleted"])
        self.assertEqual(self.opener.open.call_args.args[0].method, "DELETE")

    def test_guest_recurring_special_and_unowned_events_are_not_modified(self):
        for changes in ({"attendees": [{"email": "guest@example.org"}]}, {"recurrence": ["RRULE:FREQ=DAILY"]},
                        {"recurringEventId": "series123"}, {"organizer": {"self": False}},
                        {"eventType": "birthday"}, {"start": {"date": "2099-01-01"}}):
            for name, args in (("delete_calendar_event", {"event_id": "event12345"}),
                               ("update_calendar_event", {"event_id": "event12345", "title": "x"})):
                self.opener.open.reset_mock()
                self.opener.open.return_value = reply(event(**changes))
                self.assertEqual(self.tools.execute(name, args)["error"], "calendar_event_not_supported")
                self.assertEqual(self.opener.open.call_count, 1)

    def test_conflict_is_reported_without_retry_and_http_body_is_suppressed(self):
        body = BytesIO(b"PRIVATE_GOOGLE_ERROR")
        self.opener.open.side_effect = [reply(event()), HTTPError("https://example.test", 412, TOKEN, {}, body)]
        result = self.tools.execute("update_calendar_event", {"event_id": "event12345", "title": "x"})
        self.assertEqual(result, {"ok": False, "error": "calendar_conflict"})
        self.assertTrue(body.closed)
        self.assertEqual(self.opener.open.call_count, 2)

    def test_timeout_or_invalid_success_after_write_is_unknown_and_never_retried(self):
        args = {"title": "x", **self.list_args()}
        for failure in (URLError("PRIVATE"), reply({"unexpected": TOKEN})):
            self.opener.open.reset_mock()
            self.opener.open.side_effect = failure if isinstance(failure, BaseException) else None
            self.opener.open.return_value = failure
            result = self.tools.execute("create_calendar_event", args)
            self.assertEqual(result, {"ok": False, "error": "calendar_write_unknown"})
            self.assertEqual(self.opener.open.call_count, 1)

    def test_all_day_reads_partial_output_cap_and_bad_response_are_explicit(self):
        rows = [event(id="event" + str(1000 + n), description="🙂" * 500) for n in range(25)]
        rows[0] = event(start={"date": "2099-01-01"}, end={"date": "2099-01-02"})
        self.opener.open.return_value = reply({"items": rows})
        result = self.tools.execute("list_calendar_events", {**self.list_args(), "limit": 25})
        self.assertTrue(result["ok"])
        self.assertTrue(result["partial"])
        self.assertTrue(result["events"][0]["all_day"])
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 16384)
        self.opener.open.return_value = reply({"items": "bad"})
        self.assertEqual(self.tools.execute("list_calendar_events", self.list_args())["error"], "calendar_invalid_response")

    def test_budget_and_cancellation_stop_before_auth_and_clamp_http_timeout(self):
        budget = Mock()
        budget.remaining_seconds.return_value = .25
        tools = CalendarTools(self.connection, task_id="task", run_id="run", budget=budget)
        self.opener.open.return_value = reply({"items": []})
        tools.execute("list_calendar_events", self.list_args())
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], .25)
        self.connection.access_token.reset_mock()
        control = ExecutionControl()
        control.stop()
        with control.activate(), self.assertRaises(TaskStopped):
            tools.execute("list_calendar_events", self.list_args())
        self.connection.access_token.assert_not_called()
        budget.remaining_seconds.side_effect = BudgetExceeded("expired")
        with self.assertRaises(BudgetExceeded):
            tools.execute("list_calendar_events", self.list_args())
        self.connection.access_token.assert_not_called()


if __name__ == "__main__":
    unittest.main()
