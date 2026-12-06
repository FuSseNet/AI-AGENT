"""Offline contracts: all HTTP is mocked; no model, database or provider calls."""
from io import BytesIO
from http.client import IncompleteRead
import json
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from assistant_lab.config import ConfigError
from assistant_lab.gateway import BudgetExceeded
from assistant_lab.task_control import ExecutionControl, TaskStopped
from assistant_lab.web_search import (
    SearXNGSearchClient, WebSearchTools, load_web_search_tools,
)


KEY = "fixture-search-key"


def hit(**changes):
    return {"title": "Документация <b>Python</b>", "url": "https://docs.python.org/3/",
            "content": "Официальная справка &amp; примеры.", **changes}


def response(payload):
    reply = Mock()
    reply.headers = {"Content-Type": "application/json; charset=utf-8"}
    reply.read.return_value = json.dumps(payload, ensure_ascii=False).encode()
    reply.__enter__ = Mock(return_value=reply)
    reply.__exit__ = Mock(return_value=False)
    return reply


class WebSearchTests(unittest.TestCase):
    def setUp(self):
        self.network = patch("assistant_lab.web_search.build_opener")
        self.opener_factory = self.network.start()
        self.addCleanup(self.network.stop)
        self.opener = self.opener_factory.return_value
        self.opener.open.return_value = response({"results": [hit()]})
        self.client = SearXNGSearchClient(secrets=(KEY,))

    def test_request_uses_fixed_local_path_and_form_body(self):
        tools = WebSearchTools(self.client)
        result = tools.execute("web_search", {"query": "Python docs & syntax", "limit": 2, "freshness": "month"})
        request = self.opener.open.call_args.args[0]
        parsed = urlsplit(request.full_url)
        self.assertEqual((parsed.scheme, parsed.netloc, parsed.path), ("http", "127.0.0.1:8088", "/search"))
        self.assertEqual(parsed.query, "")
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(parse_qs(request.data.decode()), {"q": ["Python docs & syntax"], "format": ["json"],
            "categories": ["general"], "pageno": ["1"], "safesearch": ["1"], "time_range": ["month"]})
        self.assertIsNone(request.get_header("X-subscription-token"))
        self.assertNotIn("Python", request.full_url)
        self.assertEqual(result["results"][0]["title"], "Документация Python")
        self.assertEqual(result["results"][0]["snippet"], "Официальная справка & примеры.")
        self.assertEqual(result["content_kind"], "search_snippets")
        proxy, redirect = self.opener_factory.call_args.args
        self.assertEqual(proxy.proxies, {})
        self.assertIsNone(redirect.redirect_request(None, None, 302, "", {}, "http://localhost/"))

    def test_disabled_has_no_network_and_invalid_config_fails_closed(self):
        self.assertIsNone(load_web_search_tools({}))
        self.assertIsNone(load_web_search_tools({"ASSISTANT_WEB_SEARCH_PROVIDER": "disabled"}))
        for values in ({"ASSISTANT_WEB_SEARCH_PROVIDER": "other"},
                       {"ASSISTANT_WEB_SEARCH_PROVIDER": "searxng", "ASSISTANT_WEB_SEARCH_TIMEOUT": "31"}):
            with self.subTest(values=values), self.assertRaises(ConfigError):
                load_web_search_tools(values)
        self.opener.open.assert_not_called()

    def test_only_operator_selected_loopback_base_urls_are_allowed(self):
        for url in ("http://127.0.0.1:8088", "http://localhost:9000/", "https://[::1]:8088/"):
            self.assertEqual(SearXNGSearchClient(url).base_url, url.rstrip("/"))
        for url in ("http://example.org", "http://127.0.0.2:8088", "file:///private", "http://localhost:0",
                    "http://user:password@localhost", "http://localhost/search", "http://localhost?x=1",
                    "http://localhost/#fragment", "http://localhost\\@example.org", "http://localhost\n",
                    "http://localhost:65536", "http://[::1%25zone]:8088"):
            with self.subTest(url=url), self.assertRaises(ConfigError):
                SearXNGSearchClient(url)
        self.opener.open.assert_not_called()

    def test_invalid_args_and_known_credentials_do_not_leave_process(self):
        tools = load_web_search_tools({"ASSISTANT_WEB_SEARCH_PROVIDER": "searxng",
            "ASSISTANT_DATABASE_URL": KEY, "ASSISTANT_API_KEY": "fixture-gateway-key"})
        for args in ({}, {"query": ""}, {"query": "a\x1battack"}, {"query": "x", "limit": True},
                     {"query": "a" * 601}, {"query": "word " * 76}, {"query": "😀" * 600},
                     {"query": "x", "endpoint": "http://localhost"},
                     {"query": "x", "freshness": None}, {"query": "x", "freshness": "week"}):
            with self.subTest(args=args):
                self.assertEqual(tools.execute("web_search", args)["error"], "invalid_arguments")
        for secret in (KEY, "fixture-gateway-key"):
            self.assertEqual(tools.execute("web_search", {"query": "найди " + secret})["error"],
                             "web_search_sensitive_query")
        self.opener.open.assert_not_called()

    def test_http_errors_do_not_expose_provider_body_or_credentials(self):
        for status, code in ((401, "auth_failed"), (403, "json_unavailable"), (429, "rate_limited"),
                             (302, "redirect_blocked"), (503, "unavailable")):
            with self.subTest(status=status):
                body = BytesIO((KEY + " PRIVATE_PROVIDER_DETAIL").encode())
                self.opener.open.side_effect = HTTPError("https://example.test/", status, KEY, {}, body)
                result = WebSearchTools(self.client).execute("web_search", {"query": "docs"})
                self.assertEqual(result, {"ok": False, "error": "web_search_" + code})
                self.assertTrue(body.closed)

    def test_timeout_and_failed_requests_are_bounded_without_retries(self):
        self.opener.open.side_effect = URLError(TimeoutError(KEY))
        tools = WebSearchTools(self.client, max_calls=2)
        for _ in range(2):
            self.assertEqual(tools.execute("web_search", {"query": "docs"})["error"], "web_search_timeout")
        self.assertEqual(tools.execute("web_search", {"query": "docs"})["error"], "web_search_limit_reached")
        self.assertEqual(self.opener.open.call_count, 2)

    def test_interrupted_response_is_a_normal_search_error(self):
        self.opener.open.return_value.read.side_effect = IncompleteRead((KEY + " PRIVATE").encode())
        self.assertEqual(WebSearchTools(self.client).execute("web_search", {"query": "docs"}),
                         {"ok": False, "error": "web_search_unavailable"})

    def test_provider_echo_cannot_restore_key_through_html_entities(self):
        escaped = "".join("&#" + str(ord(c)) + ";" for c in KEY)
        self.opener.open.return_value = response({"results": [hit(title=escaped, content="token: " + KEY)]})
        result = WebSearchTools(self.client).execute("web_search", {"query": "docs"})
        self.assertTrue(result["ok"])
        self.assertNotIn(KEY, json.dumps(result))
        self.assertEqual(result["results"][0]["title"], "[REDACTED]")

    def test_no_hits_are_distinguished_from_invalid_response_and_failed_engines(self):
        self.opener.open.return_value = response({"results": [], "unresponsive_engines": []})
        result = WebSearchTools(self.client).execute("web_search", {"query": "no hits"})
        self.assertTrue(result["ok"])
        self.assertEqual(result["results"], [])
        self.opener.open.return_value = response({"results": [], "unresponsive_engines": [["source", "SECRET"]]})
        self.assertEqual(WebSearchTools(self.client).execute("web_search", {"query": "docs"}),
                         {"ok": False, "error": "web_search_engines_unavailable"})
        self.opener.open.return_value = response({"results": [hit()], "unresponsive_engines": [["source", "SECRET"]]})
        partial = WebSearchTools(self.client).execute("web_search", {"query": "docs"})
        self.assertTrue(partial["ok"])
        self.assertTrue(partial["partial"])
        self.assertNotIn("SECRET", json.dumps(partial))
        for payload in ({}, {"results": "broken"}, {"results": [], "unresponsive_engines": "broken"},
                        {"results": [hit(url="file:///private")]}):
            self.opener.open.return_value = response(payload)
            self.assertEqual(WebSearchTools(self.client).execute("web_search", {"query": "docs"})["error"],
                             "web_search_invalid_response")

    def test_unsafe_links_duplicates_and_large_snippets_are_not_forwarded_whole(self):
        rows = [hit(url="https://user:password@example.org"), hit(), hit(),
                hit(title="Title" * 300, url="https://example.org", content="🙂" * 4000),
                hit(url="javascript:alert(1)")]
        self.opener.open.return_value = response({"results": rows})
        result = WebSearchTools(self.client).execute("web_search", {"query": "docs"})
        self.assertTrue(result["ok"])
        self.assertTrue(result["partial"])
        self.assertEqual(len(result["results"]), 2)
        self.assertLessEqual(len(json.dumps(result, ensure_ascii=False).encode()), 16_384)
        self.assertLessEqual(len(result["results"][1]["snippet"].encode()), 1536)
        self.assertEqual(self.opener.open.call_count, 1)  # No visits to result URLs.

    def test_response_byte_cap_and_non_json_are_errors(self):
        self.opener.open.return_value.read.return_value = b"x" * (262_144 + 1)
        result = WebSearchTools(self.client).execute("web_search", {"query": "docs"})
        self.assertEqual(result["error"], "web_search_response_too_large")
        self.opener.open.return_value = response({})
        self.opener.open.return_value.headers["Content-Type"] = "text/html"
        result = WebSearchTools(self.client).execute("web_search", {"query": "docs"})
        self.assertEqual(result["error"], "web_search_invalid_response")

    def test_task_deadline_clamps_http_timeout_and_stopped_attempts_do_not_search(self):
        budget = Mock()
        budget.remaining_seconds.return_value = 0.25
        tools = WebSearchTools(self.client, budget=budget)
        tools.execute("web_search", {"query": "docs"})
        self.assertEqual(self.opener.open.call_args.kwargs["timeout"], 0.25)
        self.opener.open.reset_mock()
        control = ExecutionControl()
        control.stop()
        with control.activate(), self.assertRaises(TaskStopped):
            tools.execute("web_search", {"query": "docs"})
        self.opener.open.assert_not_called()
        budget.remaining_seconds.side_effect = BudgetExceeded("expired")
        with self.assertRaises(BudgetExceeded):
            tools.execute("web_search", {"query": "docs"})
        self.opener.open.assert_not_called()


if __name__ == "__main__":
    unittest.main()
