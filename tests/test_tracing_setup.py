"""Private Phoenix setup/provisioning boundaries, without Docker or a real DB."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


_SPEC = importlib.util.spec_from_file_location("tracing_bootstrap", Path(__file__).parents[1] / "scripts" / "bootstrap_lab.py")
bootstrap = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bootstrap)


class Cursor:
    def __init__(self, value=None):
        self.value = value

    def fetchone(self):
        return self.value


class FakeDatabase:
    def __init__(self):
        self.role = None
        self.owner = None
        self.memberships = 0
        self.calls = []
        self.connections = []
        self.reject_auth = False

    def connect(self, **kwargs):
        self.connections.append(kwargs)
        if kwargs["user"] == "phoenix" and self.reject_auth:
            raise RuntimeError("DATABASE_PASSWORD_SHOULD_NOT_APPEAR")
        database = self

        class Connection:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def execute(self, query):
                database.calls.append((kwargs["dbname"], kwargs["user"], query))
                if query.startswith("SELECT rolsuper"):
                    return Cursor(database.role)
                if query.startswith("SELECT pg_get_userbyid"):
                    return Cursor((database.owner,) if database.owner else None)
                if query.startswith("SELECT count(*) FROM pg_auth_members"):
                    return Cursor((database.memberships,))
                if query.startswith("CREATE ROLE"):
                    database.role = (False, False, False, False, False, True, False)
                if query.startswith("CREATE DATABASE"):
                    database.owner = "phoenix"
                return Cursor((1,))

        return Connection()


class TracingSetupTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / ".env").write_text("ASSISTANT_BASE_URL=http://127.0.0.1:8888/v1\n"
                                       "ASSISTANT_MODEL=local/chat\nASSISTANT_API_KEY=backend-fixture\n", encoding="utf-8")
        env_patch = patch.dict(os.environ, {}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)
        bootstrap.prepare(self.root)
        self.env = self.root / "deploy" / ".env"
        self.app = self.root / "deploy" / "assistant.env"

    def test_enable_is_idempotent_and_preserves_every_existing_setting(self):
        original_env = bootstrap._read_env(self.env)
        original_app = bootstrap._read_env(self.app)
        original_source = (self.root / ".env").read_bytes()
        original_gateway = (self.root / "deploy" / "litellm.config.json").read_bytes()
        self.assertTrue(bootstrap.configure_tracing(self.root))
        deployment, app = bootstrap._read_env(self.env), bootstrap._read_env(self.app)
        for key, value in original_env.items():
            self.assertEqual(deployment[key], value)
        for key, value in original_app.items():
            self.assertEqual(app[key], value)
        self.assertEqual(app["ASSISTANT_TRACING_ENABLED"], "true")
        self.assertEqual(app["ASSISTANT_OTLP_ENDPOINT"], "http://127.0.0.1:6006/v1/traces")
        self.assertEqual(app["ASSISTANT_TRACE_PROJECT"], "assistant-lab")
        self.assertNotIn(deployment["PHOENIX_DB_PASSWORD"], self.app.read_text())
        first = self.env.read_bytes(), self.app.read_bytes()
        self.assertFalse(bootstrap.configure_tracing(self.root))
        self.assertEqual(first, (self.env.read_bytes(), self.app.read_bytes()))
        self.assertEqual((self.root / ".env").read_bytes(), original_source)
        self.assertEqual((self.root / "deploy" / "litellm.config.json").read_bytes(), original_gateway)

    def test_invalid_port_or_project_rejected_before_writes(self):
        before = self.env.read_bytes(), self.app.read_bytes()
        for values in ({"phoenix_port": 5434}, {"phoenix_port": 4000}, {"phoenix_port": 0},
                       {"project": "not a project"}, {"project": "bad\nname"}):
            with self.subTest(values=values), self.assertRaises(bootstrap.SetupError):
                bootstrap.configure_tracing(self.root, **values)
        self.assertEqual(before, (self.env.read_bytes(), self.app.read_bytes()))

    def test_existing_unexpected_phoenix_url_is_not_overwritten(self):
        config = bootstrap._read_env(self.env)
        config["PHOENIX_DATABASE_URL"] = "postgresql://other@elsewhere/private"
        bootstrap._replace_private(self.env, bootstrap._dump_env(config))
        before = self.env.read_bytes()
        with self.assertRaises(bootstrap.SetupError):
            bootstrap.configure_tracing(self.root)
        self.assertEqual(self.env.read_bytes(), before)

    def test_missing_tracing_configuration_never_connects(self):
        def unexpected(**_):
            raise AssertionError("Must not connect")
        with self.assertRaises(bootstrap.SetupError):
            bootstrap.provision_tracing_db(self.root, connect=unexpected)

    def test_fresh_database_and_role_then_repeat_without_password_reset(self):
        bootstrap.configure_tracing(self.root)
        db = FakeDatabase()
        self.assertEqual(bootstrap.provision_tracing_db(self.root, connect=db.connect),
                         {"created_role": True, "created_database": True})
        db.calls.clear()
        self.assertEqual(bootstrap.provision_tracing_db(self.root, connect=db.connect),
                         {"created_role": False, "created_database": False})
        queries = [q for _, _, q in db.calls]
        self.assertFalse(any(q.startswith(("CREATE ROLE", "CREATE DATABASE", "ALTER ROLE", "DROP")) for q in queries))
        self.assertTrue(any(c["user"] == "phoenix" and c["dbname"] == "phoenix" for c in db.connections))
        self.assertTrue(any(q == "REVOKE ALL ON DATABASE phoenix FROM PUBLIC" for q in queries))

    def test_existing_foreign_database_or_elevated_role_is_not_adopted(self):
        bootstrap.configure_tracing(self.root)
        for owner, role, memberships in [("other", (False, False, False, False, False, True, False), 0),
                                          (None, (True, False, False, False, False, True, False), 0),
                                          ("phoenix", (False, False, False, False, False, True, False), 1)]:
            db = FakeDatabase()
            db.owner, db.role, db.memberships = owner, role, memberships
            with self.subTest(owner=owner, role=role, memberships=memberships), self.assertRaises(bootstrap.SetupError):
                bootstrap.provision_tracing_db(self.root, connect=db.connect)
            self.assertTrue(all(q.startswith("SELECT") for _, _, q in db.calls))

    def test_wrong_existing_password_is_sanitized_and_never_reset(self):
        bootstrap.configure_tracing(self.root)
        db = FakeDatabase()
        db.owner, db.role = "phoenix", (False, False, False, False, False, True, False)
        db.reject_auth = True
        with self.assertRaises(bootstrap.SetupError) as caught:
            bootstrap.provision_tracing_db(self.root, connect=db.connect)
        self.assertNotIn("DATABASE_PASSWORD_SHOULD_NOT_APPEAR", str(caught.exception))
        self.assertTrue(all(q.startswith("SELECT") for _, _, q in db.calls))

    def test_partial_role_creation_can_recover_after_authentication(self):
        bootstrap.configure_tracing(self.root)
        db = FakeDatabase()
        db.role = (False, False, False, False, False, True, False)
        result = bootstrap.provision_tracing_db(self.root, connect=db.connect)
        self.assertEqual(result, {"created_role": False, "created_database": True})
        self.assertTrue(any(c["user"] == "phoenix" and c["dbname"] == "template1" for c in db.connections))

    def test_compose_is_optional_loopback_only_and_does_not_allow_sqlite(self):
        root = Path(__file__).parents[1]
        compose = (root / "deploy" / "compose.yaml").read_text(encoding="utf-8")
        phoenix = compose.split("\n  phoenix:\n", 1)[1]
        self.assertIn("profiles: [tracing]", phoenix)
        self.assertIn("version-22.1.0-nonroot", phoenix)
        self.assertIn('127.0.0.1:${ASSISTANT_PHOENIX_PORT:-6006}:6006', phoenix)
        self.assertIn("p.scheme=='postgresql'", phoenix)
        self.assertIn("PHOENIX_ALLOWED_SANDBOX_PROVIDERS: NONE", phoenix)
        self.assertIn('PHOENIX_ALLOW_EXTERNAL_RESOURCES: "false"', phoenix)
        self.assertNotIn("4317:4317", phoenix)


if __name__ == "__main__":
    unittest.main()
