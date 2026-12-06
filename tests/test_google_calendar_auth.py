"""OAuth/storage security contracts; no HTTP, browser, model or DB is used."""
from datetime import datetime, timedelta, timezone
from io import BytesIO, StringIO
import json
import logging
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from cryptography.fernet import Fernet
from google.oauth2.credentials import Credentials

from assistant_lab.config import ConfigError
from assistant_lab.google_calendar_auth import (
    CalendarAuthError, GoogleCalendarConfig, GoogleCalendarConnection, SCOPES, TOKEN_URI,
    _safe_session, load_desktop_client,
)


CLIENT = {"installed": {"client_id": "fixture.apps.googleusercontent.com", "client_secret": "client-secret",
          "auth_uri": "https://accounts.google.com/o/oauth2/auth", "token_uri": TOKEN_URI}}


class MemoryRepository:
    def __init__(self):
        self.version, self.encrypted = 0, None

    def read(self):
        return self.version, self.encrypted

    def begin(self):
        self.version += 1
        return self.version

    def save(self, version, encrypted):
        if version != self.version:
            raise CalendarAuthError("calendar_connection_changed")
        self.version += 1
        self.encrypted = encrypted

    def clear(self):
        old = self.encrypted
        self.version += 1
        self.encrypted = None
        return old


def credentials(expired=False):
    expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=-1 if expired else 1)
    return Credentials("access-secret", refresh_token="refresh-secret", token_uri=TOKEN_URI,
                       client_id=CLIENT["installed"]["client_id"], client_secret="client-secret",
                       scopes=SCOPES, expiry=expiry)


class CalendarAuthTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        (self.root / "deploy").mkdir()
        self.client_file = self.root / "deploy/google-calendar.client.json"
        self.key_file = self.root / "deploy/google-calendar.key"
        self.client_file.write_text(json.dumps(CLIENT), encoding="utf-8")
        self.key_file.write_bytes(Fernet.generate_key())
        os.chmod(self.client_file, 0o600)
        os.chmod(self.key_file, 0o600)
        self.config = GoogleCalendarConfig.from_values(self.root, {"ASSISTANT_GOOGLE_CALENDAR_ENABLED": "true"})
        self.repo = MemoryRepository()
        self.connection = GoogleCalendarConnection(None, "owner-a", self.config, repository=self.repo)

    def persist(self, value=None):
        value = value or credentials()
        client, key = self.connection._settings()
        self.repo.save(self.repo.begin(), self.connection._encrypt(value, key))

    def test_config_and_missing_connection_are_safe_and_network_free(self):
        self.assertFalse(GoogleCalendarConfig.from_values(self.root, {}).enabled)
        with self.assertRaises(ConfigError):
            GoogleCalendarConfig.from_values(self.root, {"ASSISTANT_GOOGLE_CALENDAR_ENABLED": "maybe"})
        self.assertEqual(self.connection.status(), {"configured": True, "connected": False,
            "calendar_id": "primary", "error": "calendar_connection_required"})
        self.key_file.unlink()
        self.assertEqual(self.connection.status()["error"], "calendar_not_configured")

    def test_only_desktop_client_with_official_endpoints_is_accepted(self):
        for data in ({"web": CLIENT["installed"]},
                     {"installed": {**CLIENT["installed"], "token_uri": "https://example.test/steal"}},
                     {"installed": {**CLIENT["installed"], "auth_uri": "https://example.test/steal"}}):
            self.client_file.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(CalendarAuthError) as error:
                load_desktop_client(self.client_file)
            self.assertEqual(error.exception.code, "calendar_not_configured")

    def test_ciphertext_is_owner_bound_and_status_contains_no_credentials(self):
        self.persist()
        self.assertNotIn("refresh-secret", self.repo.encrypted)
        self.assertNotIn("access-secret", self.repo.encrypted)
        self.assertTrue(self.connection.status()["connected"])
        self.assertEqual(self.connection.access_token(), "access-secret")
        other = GoogleCalendarConnection(None, "owner-b", self.config, repository=self.repo)
        self.assertFalse(other.status()["connected"])
        self.assertNotIn("secret", json.dumps(self.connection.status()))

    def test_refresh_uses_no_proxy_or_redirects_and_persists_new_token(self):
        self.persist(credentials(expired=True))
        def refresh(value, request):
            value.token = "renewed-secret"
            value.expiry = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(days=1)
        with patch.object(Credentials, "refresh", refresh), patch("requests.Session") as session:
            self.assertEqual(self.connection.access_token(), "renewed-secret")
            self.assertFalse(session.return_value.trust_env)
            session.return_value.close.assert_called()
        self.assertEqual(self.connection.access_token(), "renewed-secret")

    def test_late_refresh_cannot_restore_disconnected_grant(self):
        self.persist(credentials(expired=True))
        def refresh(value, request):
            value.token = "late-token"
            self.repo.clear()
        with patch.object(Credentials, "refresh", refresh), patch("requests.Session"):
            with self.assertRaises(CalendarAuthError) as error:
                self.connection.access_token()
        self.assertEqual(error.exception.code, "calendar_connection_changed")
        self.assertIsNone(self.repo.encrypted)

    def test_disconnect_removes_grant_even_if_remote_revocation_fails(self):
        self.persist()
        with patch("assistant_lab.google_calendar_auth.build_opener") as opener:
            opener.return_value.open.side_effect = RuntimeError("PRIVATE_PROVIDER_BODY")
            result = self.connection.disconnect()
        self.assertEqual(result, {"disconnected": True, "revoked": False})
        self.assertIsNone(self.repo.encrypted)
        self.assertEqual(self.connection.status()["error"], "calendar_connection_required")

    def test_connect_uses_pkce_keeps_code_out_of_results_and_honors_cancel(self):
        flow = Mock()
        flow.credentials = credentials()
        with patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_config", return_value=flow) as factory, \
             patch.object(self.connection, "_browser_code", return_value="one-time-private-code"):
            result = self.connection.connect()
        self.assertTrue(result["connected"])
        self.assertTrue(factory.call_args.kwargs["autogenerate_code_verifier"])
        flow.fetch_token.assert_called_once_with(code="one-time-private-code", timeout=10, allow_redirects=False)
        self.assertNotIn("secret", json.dumps(result))
        canceled = threading.Event()
        canceled.set()
        flow.fetch_token.reset_mock()
        with patch("google_auth_oauthlib.flow.InstalledAppFlow.from_client_config", return_value=flow), \
             patch.object(self.connection, "_browser_code", return_value="unused"):
            with self.assertRaises(CalendarAuthError) as error:
                self.connection.connect(cancel_event=canceled)
        self.assertEqual(error.exception.code, "calendar_auth_canceled")
        flow.fetch_token.assert_not_called()

    def test_callback_checks_host_and_state_and_never_logs_code(self):
        flow = Mock()
        flow.authorization_url.return_value = ("https://accounts.google.com/o/oauth2/auth?state=expected", "expected")
        responses = []
        requests = [("127.0.0.1:33221", "/oauth2/callback?state=wrong&code=stolen"),
                    ("evil.test", "/oauth2/callback?state=expected&code=stolen"),
                    ("127.0.0.1:33221", "/oauth2/callback?state=expected&code=private-code")]
        class Server:
            server_port = 33221
            def __init__(self, address, handler):
                self.address, self.handler = address, handler
            def __enter__(self):
                return self
            def __exit__(self, *args):
                pass
            def handle_request(self):
                host, path = requests.pop(0)
                request = object.__new__(self.handler)
                request.path, request.headers, request.wfile = path, {"Host": host}, BytesIO()
                request.send_error = lambda status: responses.append(status)
                request.send_response = lambda status: responses.append(status)
                request.send_header = Mock()
                request.end_headers = Mock()
                request.do_GET()
        out, err = StringIO(), StringIO()
        with patch("assistant_lab.google_calendar_auth.HTTPServer", Server), \
             patch("assistant_lab.google_calendar_auth.webbrowser.open", return_value=True), \
             patch("sys.stdout", out), patch("sys.stderr", err):
            self.assertEqual(self.connection._browser_code(flow, threading.Event(), 10), "private-code")
        self.assertEqual(responses, [400, 404, 200])
        self.assertEqual(flow.redirect_uri, "http://127.0.0.1:33221/oauth2/callback")
        self.assertNotIn("private-code", out.getvalue() + err.getvalue())

    def test_oauth_session_only_calls_fixed_token_endpoint(self):
        session = Mock()
        original = session.request
        _safe_session(session)
        session.request("POST", TOKEN_URI, timeout=100, allow_redirects=True)
        self.assertEqual(original.call_args.kwargs["timeout"], 10)
        self.assertFalse(original.call_args.kwargs["allow_redirects"])
        self.assertFalse(session.trust_env)
        with self.assertRaises(CalendarAuthError):
            session.request("POST", "https://example.test/steal")

    def test_revoked_refresh_invalidates_only_the_same_grant_and_sdk_logs_are_suppressed(self):
        from google.auth.exceptions import RefreshError
        self.persist(credentials(expired=True))
        with patch.object(Credentials, "refresh", side_effect=RefreshError("PRIVATE_TOKEN_DETAIL")), \
             patch("requests.Session"):
            with self.assertRaises(CalendarAuthError) as error:
                self.connection.access_token()
        self.assertEqual(error.exception.code, "calendar_connection_required")
        self.assertFalse(self.connection.status()["connected"])
        output = StringIO()
        logger = logging.getLogger("requests_oauthlib.oauth2_session")
        handler = logging.StreamHandler(output)
        logger.addHandler(handler)
        old_level = logger.level
        logger.setLevel(logging.DEBUG)
        try:
            logger.debug("PRIVATE_TOKEN_DETAIL")
            self.assertEqual(output.getvalue(), "")
        finally:
            logger.removeHandler(handler)
            logger.setLevel(old_level)


if __name__ == "__main__":
    unittest.main()
