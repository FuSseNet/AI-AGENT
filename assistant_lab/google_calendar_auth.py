"""Desktop Google OAuth; encrypted owner-bound grants never enter conversations.

OAuth runs only after a local UI action. No token/code is accepted from a model.
The browser callback is ephemeral loopback; SQL versions fence stale callbacks
and token refreshes after a disconnect or a newer connection attempt.
"""
from __future__ import annotations

from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import logging
import os
from pathlib import Path
import secrets
import stat
import threading
from time import monotonic
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener
import webbrowser

from .config import ConfigError
from .storage import checked_text


PROVIDER = "google-calendar"
SCOPES = ("https://www.googleapis.com/auth/calendar.events.owned",)
TOKEN_URI = "https://oauth2.googleapis.com/token"
_AUTH_URIS = {"https://accounts.google.com/o/oauth2/auth", "https://accounts.google.com/o/oauth2/v2/auth"}


class _NoOAuthPayloadLogs(logging.Filter):
    def filter(self, record):
        return False


def _suppress_oauth_payload_logs():
    # These SDKs can log token requests/responses at DEBUG. Our application logs
    # only safe operation metadata; SDK payload logging is never enabled here.
    prefixes = ("oauthlib", "requests_oauthlib", "google_auth_oauthlib", "google.auth", "google.oauth2")
    names = set(prefixes) | {name for name in list(logging.Logger.manager.loggerDict)
                             if any(name == prefix or name.startswith(prefix + ".") for prefix in prefixes)}
    for name in names:
        logger = logging.getLogger(name)
        if not any(isinstance(item, _NoOAuthPayloadLogs) for item in logger.filters):
            logger.addFilter(_NoOAuthPayloadLogs())


class CalendarAuthError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, repr=False)
class GoogleCalendarConfig:
    enabled: bool
    client_file: Path
    key_file: Path

    @classmethod
    def from_values(cls, root: Path, values: dict[str, str]):
        enabled = values.get("ASSISTANT_GOOGLE_CALENDAR_ENABLED", "false").strip().lower()
        if enabled not in {"true", "false"}:
            raise ConfigError("ASSISTANT_GOOGLE_CALENDAR_ENABLED должен быть true или false.")
        def path(name, default):
            value = values.get(name, default)
            if not isinstance(value, str) or not value or "\x00" in value:
                raise ConfigError("Некорректный путь настроек Google Calendar.")
            target = Path(value)
            return Path(os.path.abspath(target if target.is_absolute() else root / target))
        return cls(enabled == "true",
                   path("ASSISTANT_GOOGLE_CALENDAR_CLIENT_FILE", "deploy/google-calendar.client.json"),
                   path("ASSISTANT_GOOGLE_CALENDAR_KEY_FILE", "deploy/google-calendar.key"))


def _read_private(path: Path, maximum: int, *, require_private: bool = True) -> bytes:
    try:
        for component in [*reversed(path.parents), path]:
            info = component.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or component != path and not stat.S_ISDIR(info.st_mode)):
                raise ValueError()
        before = path.lstat()
        if (not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > maximum
                or require_private and os.name == "posix" and before.st_mode & 0o077):
            raise ValueError()
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_ino, opened.st_dev, opened.st_nlink) != (before.st_ino, before.st_dev, 1):
                raise ValueError()
            raw = stream.read(maximum + 1)
        if len(raw) > maximum:
            raise ValueError()
        return raw
    except (OSError, ValueError):
        raise CalendarAuthError("calendar_not_configured") from None


def load_desktop_client(path: Path, *, require_private: bool = True) -> dict:
    try:
        path = Path(os.path.abspath(path))
        data = json.loads(_read_private(path, 32_768, require_private=require_private).decode("utf-8-sig"))
        installed = data["installed"]
        if (not isinstance(installed, dict) or installed.get("auth_uri") not in _AUTH_URIS
                or installed.get("token_uri") != TOKEN_URI
                or not isinstance(installed.get("client_id"), str)
                or not installed["client_id"].endswith(".apps.googleusercontent.com")
                or not isinstance(installed.get("client_secret"), str) or not installed["client_secret"]
                or len(installed["client_secret"]) > 4096):
            raise ValueError()
        # Ignore discovery URLs/redirect URIs from the downloaded JSON. The
        # application generates and verifies its own exact loopback callback.
        return {"installed": {name: installed[name] for name in
                ("client_id", "client_secret", "auth_uri", "token_uri")}}
    except CalendarAuthError:
        raise
    except (ValueError, KeyError, TypeError, UnicodeError, RecursionError):
        raise CalendarAuthError("calendar_not_configured") from None


class _CredentialRepository:
    def __init__(self, store, owner):
        self.store, self.owner = store, owner

    def read(self):
        with self.store.connection() as conn:
            row = conn.execute("SELECT version,encrypted_credentials FROM assistant_lab.integration_credentials "
                               "WHERE owner_id=%s AND provider=%s", (self.owner, PROVIDER)).fetchone()
        return (int(row["version"]), row["encrypted_credentials"]) if row else (0, None)

    def begin(self):
        with self.store.connection() as conn:
            row = conn.execute("""INSERT INTO assistant_lab.integration_credentials(owner_id,provider,version)
                VALUES(%s,%s,1) ON CONFLICT(owner_id,provider) DO UPDATE
                SET version=integration_credentials.version+1,updated_at=now() RETURNING version""",
                (self.owner, PROVIDER)).fetchone()
        return int(row["version"])

    def save(self, version, encrypted):
        with self.store.connection() as conn:
            row = conn.execute("""UPDATE assistant_lab.integration_credentials
                SET version=version+1,encrypted_credentials=%s,updated_at=now()
                WHERE owner_id=%s AND provider=%s AND version=%s RETURNING version""",
                (encrypted, self.owner, PROVIDER, version)).fetchone()
        if row is None:
            raise CalendarAuthError("calendar_connection_changed")

    def clear(self):
        with self.store.connection() as conn:
            conn.execute("INSERT INTO assistant_lab.integration_credentials(owner_id,provider) VALUES(%s,%s) "
                         "ON CONFLICT DO NOTHING", (self.owner, PROVIDER))
            row = conn.execute("SELECT encrypted_credentials FROM assistant_lab.integration_credentials "
                               "WHERE owner_id=%s AND provider=%s FOR UPDATE", (self.owner, PROVIDER)).fetchone()
            conn.execute("UPDATE assistant_lab.integration_credentials SET version=version+1,"
                         "encrypted_credentials=NULL,updated_at=now() WHERE owner_id=%s AND provider=%s",
                         (self.owner, PROVIDER))
        return row["encrypted_credentials"]


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _safe_session(session):
    """Keep OAuth HTTP out of environment proxies and redirect chains."""
    session.trust_env = False
    original = session.request
    def request(method, url, **kwargs):
        if url not in {TOKEN_URI, "https://oauth2.googleapis.com/revoke"}:
            raise CalendarAuthError("calendar_auth_invalid_response")
        kwargs["allow_redirects"] = False
        kwargs["timeout"] = min(float(kwargs.get("timeout") or 10), 10)
        return original(method, url, **kwargs)
    session.request = request
    return session


class GoogleCalendarConnection:
    calendar_id = "primary"

    def __init__(self, store, owner_id: str, config: GoogleCalendarConfig, *, repository=None):
        self.owner = checked_text(owner_id, "Владелец календаря", 256)
        self.config = config
        self._repository = repository or _CredentialRepository(store, self.owner)

    def _dependencies(self):
        try:
            from cryptography.fernet import Fernet
            from google.oauth2.credentials import Credentials
            from google_auth_oauthlib.flow import InstalledAppFlow
            _suppress_oauth_payload_logs()
            return Fernet, Credentials, InstalledAppFlow
        except ImportError:
            raise CalendarAuthError("calendar_dependencies_missing") from None

    def _settings(self):
        if not self.config.enabled:
            raise CalendarAuthError("calendar_disabled")
        Fernet, _, _ = self._dependencies()
        client = load_desktop_client(self.config.client_file)
        try:
            key = Fernet(_read_private(self.config.key_file, 1024).strip())
        except CalendarAuthError:
            raise
        except Exception:
            raise CalendarAuthError("calendar_not_configured") from None
        return client, key

    def _encrypt(self, credentials, key):
        payload = {"owner_id": self.owner, "provider": PROVIDER,
                   "credentials": json.loads(credentials.to_json())}
        raw = json.dumps(payload, ensure_ascii=False).encode()
        if len(raw) > 32_768:
            raise CalendarAuthError("calendar_auth_invalid_response")
        return key.encrypt(raw).decode("ascii")

    def _decrypt(self, encrypted, key, client):
        if encrypted is None:
            raise CalendarAuthError("calendar_connection_required")
        try:
            _, Credentials, _ = self._dependencies()
            if not isinstance(encrypted, str) or len(encrypted) > 65_536:
                raise ValueError()
            payload = json.loads(key.decrypt(encrypted.encode("ascii")).decode())
            data = payload["credentials"]
            if (payload["owner_id"] != self.owner or payload["provider"] != PROVIDER
                    or data.get("token_uri") != TOKEN_URI
                    or data.get("client_id") != client["installed"]["client_id"]
                    or data.get("client_secret") != client["installed"]["client_secret"]
                    or set(SCOPES) - set(data.get("scopes", []))):
                raise ValueError()
            credentials = Credentials.from_authorized_user_info(data, scopes=SCOPES)
            if not credentials.refresh_token:
                raise ValueError()
            return credentials
        except CalendarAuthError:
            raise
        except Exception:
            raise CalendarAuthError("calendar_connection_required") from None

    def status(self) -> dict:
        result = {"configured": False, "connected": False, "calendar_id": self.calendar_id, "error": None}
        try:
            client, key = self._settings()
            result["configured"] = True
            _, encrypted = self._repository.read()
            self._decrypt(encrypted, key, client)
            result["connected"] = True
        except CalendarAuthError as error:
            result["error"] = error.code
        except Exception:
            result["error"] = "calendar_auth_unavailable"
        return result

    def connect(self, cancel_event=None, timeout_seconds: int = 180) -> dict:
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 600:
            raise CalendarAuthError("calendar_auth_invalid_response")
        canceled = cancel_event if cancel_event is not None else threading.Event()
        flow = None
        try:
            client, key = self._settings()
            _, _, InstalledAppFlow = self._dependencies()
            version = self._repository.begin()
            flow = InstalledAppFlow.from_client_config(client, scopes=SCOPES, autogenerate_code_verifier=True)
            _safe_session(flow.oauth2session)
            code = self._browser_code(flow, canceled, timeout_seconds)
            if canceled.is_set():
                raise CalendarAuthError("calendar_auth_canceled")
            flow.fetch_token(code=code, timeout=10, allow_redirects=False)
            credentials = flow.credentials
            granted = credentials.granted_scopes if credentials.granted_scopes is not None else credentials.scopes
            if (not credentials.refresh_token or not credentials.token or set(SCOPES) - set(granted or ())):
                raise CalendarAuthError("calendar_auth_declined")
            if canceled.is_set():
                raise CalendarAuthError("calendar_auth_canceled")
            self._repository.save(version, self._encrypt(credentials, key))
            return {"configured": True, "connected": True, "calendar_id": self.calendar_id, "error": None}
        except CalendarAuthError:
            raise
        except Exception:
            raise CalendarAuthError("calendar_auth_unavailable") from None
        finally:
            if flow is not None:
                try:
                    flow.oauth2session.close()
                except Exception:
                    pass

    @staticmethod
    def _browser_code(flow, canceled, timeout_seconds):
        received = {}
        class Callback(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass  # The request path contains the authorization code/state.

            def do_GET(self):
                parts = urlsplit(self.path)
                if (parts.path != "/oauth2/callback" or parts.scheme or parts.netloc
                        or self.headers.get("Host") != expected_host or len(self.path) > 16_384):
                    self.send_error(404)
                    return
                try:
                    args = parse_qs(parts.query, keep_blank_values=True, strict_parsing=True)
                    if any(len(values) != 1 for values in args.values()):
                        raise ValueError()
                    if not secrets.compare_digest(args.get("state", [""])[0], state):
                        raise ValueError()
                    if "error" in args:
                        received["error"] = "calendar_auth_declined"
                    elif args.get("code", [""])[0]:
                        received["code"] = args["code"][0]
                    else:
                        raise ValueError()
                    body = "Google Calendar: return to the application. You may close this tab.".encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                except (ValueError, UnicodeError):
                    self.send_error(400)

        class LoopbackServer(HTTPServer):
            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(1)
                return connection, address

            def handle_error(self, request, client_address):
                pass  # Never print callback paths, codes or raw exceptions.

        with LoopbackServer(("127.0.0.1", 0), Callback) as server:
            server.timeout = 0.25
            expected_host = f"127.0.0.1:{server.server_port}"
            flow.redirect_uri = f"http://{expected_host}/oauth2/callback"
            url, state = flow.authorization_url(access_type="offline", prompt="consent")
            parts = urlsplit(url)
            if parts.scheme != "https" or parts.netloc != "accounts.google.com":
                raise CalendarAuthError("calendar_auth_invalid_response")
            if canceled.is_set():
                raise CalendarAuthError("calendar_auth_canceled")
            if not webbrowser.open(url, new=1, autoraise=True):
                raise CalendarAuthError("calendar_browser_unavailable")
            deadline = monotonic() + timeout_seconds
            while not received:
                if canceled.is_set():
                    raise CalendarAuthError("calendar_auth_canceled")
                if monotonic() >= deadline:
                    raise CalendarAuthError("calendar_auth_timeout")
                server.handle_request()
            if "error" in received:
                raise CalendarAuthError(received["error"])
            return received["code"]

    def access_token(self) -> str:
        try:
            client, key = self._settings()
            version, encrypted = self._repository.read()
            credentials = self._decrypt(encrypted, key, client)
            if not credentials.valid:
                import requests
                from google.auth.transport.requests import Request as AuthRequest
                from google.auth.exceptions import RefreshError
                _suppress_oauth_payload_logs()
                session = _safe_session(requests.Session())
                try:
                    credentials.refresh(AuthRequest(session=session))
                except RefreshError as error:
                    # invalid_grant/revocation needs another browser connection;
                    # raw provider diagnostics are deliberately not returned.
                    if not getattr(error, "retryable", False):
                        self._repository.save(version, None)
                        raise CalendarAuthError("calendar_connection_required") from None
                    raise CalendarAuthError("calendar_auth_unavailable") from None
                finally:
                    session.close()
                granted = credentials.granted_scopes if credentials.granted_scopes is not None else credentials.scopes
                if set(SCOPES) - set(granted or ()):
                    raise CalendarAuthError("calendar_connection_required")
                self._repository.save(version, self._encrypt(credentials, key))
            if not isinstance(credentials.token, str) or not credentials.token:
                raise CalendarAuthError("calendar_connection_required")
            return credentials.token
        except CalendarAuthError:
            raise
        except Exception:
            raise CalendarAuthError("calendar_auth_unavailable") from None

    def disconnect(self) -> dict:
        # Clear first even if the private key/client was removed or Google is
        # unavailable. A stale browser callback cannot recreate this grant.
        try:
            encrypted = self._repository.clear()
        except Exception:
            raise CalendarAuthError("calendar_auth_unavailable") from None
        revoked = False
        try:
            client, key = self._settings()
            credentials = self._decrypt(encrypted, key, client)
            request = Request("https://oauth2.googleapis.com/revoke", method="POST",
                data=urlencode({"token": credentials.refresh_token}).encode(),
                headers={"Content-Type": "application/x-www-form-urlencoded"})
            with build_opener(ProxyHandler({}), _NoRedirect()).open(request, timeout=10) as response:
                revoked = response.status == 200
        except HTTPError as error:
            error.close()
        except Exception:
            pass
        return {"disconnected": True, "revoked": revoked}
