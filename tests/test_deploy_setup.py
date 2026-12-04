"""Private bootstrap contracts; no Docker, real network or user's .env needed."""

from contextlib import redirect_stdout, redirect_stderr
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


_SPEC = importlib.util.spec_from_file_location("lab_bootstrap", Path(__file__).parents[1] / "scripts" / "bootstrap_lab.py")
bootstrap = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(bootstrap)


class DeploymentSetupTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.source = self.root / ".env"
        self.source.write_text("ASSISTANT_BASE_URL=http://127.0.0.1:8888/v1\n"
                               "ASSISTANT_MODEL=unsloth/Inkling-2-Mini-GGUF:UD-IQ4_XS\n"
                               "ASSISTANT_API_KEY=source-key-never-copy\n", encoding="utf-8")
        env_patch = patch.dict(os.environ, {}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def prepare(self, **kwargs):
        return bootstrap.prepare(self.root, **kwargs)

    def test_prepare_preserves_source_and_separates_credentials(self):
        original = self.source.read_bytes()
        self.assertTrue(self.prepare())
        self.assertEqual(self.source.read_bytes(), original)
        deployment = bootstrap._read_env(self.root / "deploy" / ".env")
        app = bootstrap._read_env(self.root / "deploy" / "assistant.env")
        self.assertEqual(app["ASSISTANT_API_KEY"], "")
        self.assertEqual(app["ASSISTANT_GATEWAY_URL"], "http://127.0.0.1:4000/v1")
        self.assertEqual(app["ASSISTANT_MODEL"], "assistant-local")
        self.assertEqual(app["ASSISTANT_EMBEDDING_MODEL"], "")
        self.assertEqual(app["ASSISTANT_CONTEXT_TOKENS"], "8192")
        self.assertEqual(app["ASSISTANT_MAX_TOKENS"], "1024")
        self.assertEqual(app["ASSISTANT_READ_BUDGET"], "4096")
        self.assertIn("postgresql://assistant:", app["ASSISTANT_DATABASE_URL"])
        self.assertIn("@127.0.0.1:5434/assistant", app["ASSISTANT_DATABASE_URL"])
        self.assertEqual(deployment["UNSLOTH_API_BASE"], "http://host.docker.internal:8888/v1")
        self.assertEqual(deployment["LITELLM_UPSTREAM_CHAT_MODEL"],
                         "openai/unsloth/Inkling-2-Mini-GGUF:UD-IQ4_XS")
        self.assertNotEqual(deployment["LITELLM_DB_PASSWORD"], deployment["ASSISTANT_DB_PASSWORD"])
        self.assertNotIn(deployment["LITELLM_MASTER_KEY"], (self.root / "deploy" / "assistant.env").read_text())
        self.assertEqual(deployment["UNSLOTH_API_KEY"], "source-key-never-copy")
        self.assertNotIn("source-key-never-copy", (self.root / "deploy" / "assistant.env").read_text())
        self.assertNotIn("source-key-never-copy", (self.root / "deploy" / "litellm.config.json").read_text())

    def test_prepare_is_idempotent_without_rotation(self):
        self.prepare()
        first = {p.name: p.read_bytes() for p in (self.root / "deploy").iterdir()}
        self.assertFalse(self.prepare(model="another-model"))
        self.assertEqual(first, {p.name: p.read_bytes() for p in (self.root / "deploy").iterdir()})

    def test_explicit_context_window_and_invalid_value(self):
        with self.assertRaises(bootstrap.SetupError):
            self.prepare(context_tokens=1024)
        self.assertFalse((self.root / "deploy" / ".env").exists())
        self.prepare(context_tokens=24000)
        app = bootstrap._read_env(self.root / "deploy" / "assistant.env")
        self.assertEqual(app["ASSISTANT_CONTEXT_TOKENS"], "24000")

    def test_partial_setup_does_not_overwrite_secrets(self):
        deploy = self.root / "deploy"
        deploy.mkdir()
        (deploy / ".env").write_text("existing-secret", encoding="utf-8")
        with self.assertRaises(bootstrap.SetupError):
            self.prepare()
        self.assertEqual((deploy / ".env").read_text(), "existing-secret")

    def test_embedding_route_only_exists_when_explicitly_configured(self):
        self.prepare(embedding_model="local/embed", embedding_base_url="http://localhost:9000/v1")
        configuration = json.loads((self.root / "deploy" / "litellm.config.json").read_text())
        self.assertEqual([x["model_name"] for x in configuration["model_list"]],
                         ["assistant-local", "assistant-embedding"])
        app = bootstrap._read_env(self.root / "deploy" / "assistant.env")
        self.assertEqual(app["ASSISTANT_EMBEDDING_MODEL"], "assistant-embedding")

    def test_incomplete_embedding_configuration_rejected_before_writes(self):
        with self.assertRaises(bootstrap.SetupError):
            self.prepare(embedding_model="local/embed")
        self.assertFalse((self.root / "deploy" / ".env").exists())

    def configure(self, **kwargs):
        options = {"model": "unsloth/embeddinggemma-2", "base_url": "http://127.0.0.1:8888/v1",
                   "identity": "unsloth/embeddinggemma-2@revision:search-v1:768", "profile": "embeddinggemma2",
                   "use_unsloth_key": True}
        options.update(kwargs)
        return bootstrap.configure_embedding(self.root, **options)

    def test_configure_embedding_preserves_credentials_chat_and_custom_config(self):
        self.prepare()
        deploy = self.root / "deploy"
        before_env = bootstrap._read_env(deploy / ".env")
        app = bootstrap._read_env(deploy / "assistant.env")
        app["ASSISTANT_API_KEY"] = "sk-" + "r" * 40
        bootstrap._replace_private(deploy / "assistant.env", bootstrap._dump_env(app))
        before_app = dict(app)
        config = json.loads((deploy / "litellm.config.json").read_text())
        config["custom_setting"] = {"retain": [1, 2]}
        config["model_list"][0]["custom_chat_field"] = "keep"
        bootstrap._replace_private(deploy / "litellm.config.json", json.dumps(config))
        before_config = config
        self.assertTrue(self.configure())
        after_env = bootstrap._read_env(deploy / ".env")
        after_app = bootstrap._read_env(deploy / "assistant.env")
        after_config = json.loads((deploy / "litellm.config.json").read_text())
        for key in before_env.keys() - {"EMBEDDING_API_BASE", "EMBEDDING_UPSTREAM_MODEL", "EMBEDDING_API_KEY"}:
            self.assertEqual(before_env[key], after_env[key], key)
        for key in before_app.keys() - {"ASSISTANT_EMBEDDING_MODEL"}:
            self.assertEqual(before_app[key], after_app[key], key)
        self.assertEqual(after_env["EMBEDDING_API_KEY"], before_env["UNSLOTH_API_KEY"])
        self.assertEqual(after_env["EMBEDDING_API_BASE"], "http://host.docker.internal:8888/v1")
        self.assertEqual(after_config["model_list"][0], before_config["model_list"][0])
        self.assertEqual(after_config["custom_setting"], before_config["custom_setting"])
        self.assertEqual(after_app["ASSISTANT_EMBEDDING_PROFILE"], "embeddinggemma2")
        self.assertEqual(after_app["ASSISTANT_EMBEDDING_ID"], "unsloth/embeddinggemma-2@revision:search-v1:768")
        snapshot = {p.name: p.read_bytes() for p in deploy.iterdir()}
        self.assertFalse(self.configure())
        self.assertEqual(snapshot, {p.name: p.read_bytes() for p in deploy.iterdir()})

    def test_configure_embedding_new_endpoint_does_not_inherit_secret(self):
        self.prepare()
        self.configure()
        self.configure(base_url="http://127.0.0.1:9999/v1", use_unsloth_key=False)
        deployment = bootstrap._read_env(self.root / "deploy" / ".env")
        self.assertEqual(deployment["EMBEDDING_API_KEY"], "local-not-secret")

    def test_configure_embedding_key_env_and_validation_before_writes(self):
        self.prepare()
        deploy = self.root / "deploy"
        initial = {p.name: p.read_bytes() for p in deploy.iterdir()}
        for options in ({"identity": "bad identity"}, {"profile": "unknown"},
                        {"api_key_env": "MISSING_KEY", "use_unsloth_key": False},
                        {"api_key_env": "BAD-VAR", "use_unsloth_key": False},
                        {"api_key_env": "KEY"}):
            with self.subTest(options=options), self.assertRaises(bootstrap.SetupError):
                self.configure(**options)
            self.assertEqual(initial, {p.name: p.read_bytes() for p in deploy.iterdir()})
        with patch.dict(os.environ, {"EMBEDDING_TEST_KEY": "environment-private-key"}):
            self.configure(api_key_env="EMBEDDING_TEST_KEY", use_unsloth_key=False)
        self.assertEqual(bootstrap._read_env(deploy / ".env")["EMBEDDING_API_KEY"], "environment-private-key")
        self.assertNotIn("environment-private-key", (deploy / "assistant.env").read_text())
        self.assertNotIn("environment-private-key", (deploy / "litellm.config.json").read_text())

    def test_configure_embedding_duplicate_route_refuses_without_changes(self):
        self.prepare(embedding_model="first", embedding_base_url="http://localhost:9000/v1")
        path = self.root / "deploy" / "litellm.config.json"
        config = json.loads(path.read_text())
        config["model_list"].append(config["model_list"][1])
        bootstrap._replace_private(path, json.dumps(config))
        initial = {p.name: p.read_bytes() for p in path.parent.iterdir()}
        with self.assertRaises(bootstrap.SetupError):
            self.configure()
        self.assertEqual(initial, {p.name: p.read_bytes() for p in path.parent.iterdir()})

    def test_existing_key_scope_sync_uses_hash_and_preserves_budget_and_key(self):
        self.prepare()
        bootstrap.provision_key(self.root, request_json=lambda *_: {"key": "sk-" + "v" * 40})
        self.configure()
        deploy = self.root / "deploy"
        initial = {p.name: p.read_bytes() for p in deploy.iterdir()}
        calls, scope = [], ["assistant-local"]
        def fake(url, key, body):
            nonlocal scope
            calls.append((url, key, body))
            if "/key/info?" in url:
                self.assertIsNone(body)
                self.assertNotIn("sk-", url)
                self.assertEqual(len(url.rsplit("=", 1)[1]), 64)
                return {"info": {"models": list(scope), "max_budget": 1, "spend": .1}}
            self.assertTrue(url.endswith("/key/update"))
            self.assertEqual(set(body), {"key", "models"})
            scope = body["models"]
            return {"models": scope}
        self.assertTrue(bootstrap.provision_key(self.root, request_json=fake))
        self.assertEqual(scope, ["assistant-local", "assistant-embedding"])
        self.assertEqual(len(calls), 3)
        self.assertFalse(bootstrap.provision_key(self.root, request_json=fake))
        self.assertEqual(len(calls), 4)
        self.assertEqual(initial, {p.name: p.read_bytes() for p in deploy.iterdir()})

    def test_unexpected_or_unconfirmed_key_scope_never_generates_replacement(self):
        self.prepare()
        bootstrap.provision_key(self.root, request_json=lambda *_: {"key": "sk-" + "v" * 40})
        self.configure()
        for scope in ([], ["*"], ["other-provider"], ["assistant-local", "assistant-local"], [{}], None):
            calls = []
            def fake(url, key, body):
                calls.append(url)
                return {"info": {"models": scope}}
            with self.subTest(scope=scope), self.assertRaises(bootstrap.SetupError):
                bootstrap.provision_key(self.root, request_json=fake)
            self.assertEqual(len(calls), 1)
        calls = []
        def unconfirmed(url, key, body):
            calls.append(url)
            return {"info": {"models": ["assistant-local"]}}
        with self.assertRaises(bootstrap.SetupError):
            bootstrap.provision_key(self.root, request_json=unconfirmed)
        self.assertEqual(len(calls), 3)
        self.assertFalse(any(url.endswith("/key/generate") for url in calls))

    def test_provision_key_is_scoped_and_never_uses_master_for_app(self):
        self.prepare()
        calls = []
        def fake(url, key, body):
            calls.append((url, key, body))
            return {"key": "sk-" + "v" * 40}
        self.assertTrue(bootstrap.provision_key(self.root, request_json=fake))
        self.assertFalse(bootstrap.provision_key(self.root, request_json=fake))
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "http://127.0.0.1:4000/key/generate")
        self.assertEqual(calls[0][2]["models"], ["assistant-local"])
        app = bootstrap._read_env(self.root / "deploy" / "assistant.env")
        self.assertEqual(app["ASSISTANT_API_KEY"], "sk-" + "v" * 40)
        self.assertNotEqual(app["ASSISTANT_API_KEY"], calls[0][1])

    def test_invalid_key_response_leaves_application_blocked(self):
        self.prepare()
        master = bootstrap._read_env(self.root / "deploy" / ".env")["LITELLM_MASTER_KEY"]
        for key in [None, "not-a-key", master, "sk-" + "a" * 20 + "\nINJECT=x"]:
            with self.subTest(key_present=key is not None):
                with self.assertRaises(bootstrap.SetupError):
                    bootstrap.provision_key(self.root, request_json=lambda *_: {"key": key})
        self.assertEqual(bootstrap._read_env(self.root / "deploy" / "assistant.env")["ASSISTANT_API_KEY"], "")

    def test_bootstrap_outputs_statuses_without_credentials(self):
        output, errors = io.StringIO(), io.StringIO()
        with patch.object(bootstrap, "ROOT", self.root), redirect_stdout(output), redirect_stderr(errors):
            self.assertEqual(bootstrap.main(["prepare"]), 0)
        deployment = bootstrap._read_env(self.root / "deploy" / ".env")
        text = output.getvalue() + errors.getvalue()
        self.assertIn("No services started", text)
        for name in ["POSTGRES_PASSWORD", "LITELLM_MASTER_KEY", "LITELLM_SALT_KEY", "ASSISTANT_DB_PASSWORD"]:
            self.assertNotIn(deployment[name], text)
        self.assertNotIn("source-key-never-copy", text)

    def test_loopback_conversion_and_unsafe_urls(self):
        self.assertEqual(bootstrap.container_base_url("http://[::1]:8888/"),
                         "http://host.docker.internal:8888/v1")
        for url in ["http://user:secret@localhost:8888/v1", "http://localhost:8888/v1?x=y",
                    "file:///tmp/x", "http://localhost:0", "http://localhost/v1#x"]:
            with self.subTest(kind=url.split(":")[0]):
                with self.assertRaises(bootstrap.SetupError):
                    bootstrap.container_base_url(url)

    def test_migrations_use_quoted_psql_identifiers_and_separate_roles(self):
        source = (Path(__file__).parents[1] / "deploy" / "initdb" / "10-create-databases.sh").read_text()
        self.assertIn('CREATE ROLE :"litellm_user" LOGIN PASSWORD :\'litellm_password\'', source)
        self.assertIn('CREATE ROLE :"assistant_user" LOGIN PASSWORD :\'assistant_password\'', source)
        self.assertIn("NOSUPERUSER NOCREATEDB NOCREATEROLE", source)
        self.assertIn("CREATE EXTENSION IF NOT EXISTS vector", source)
        self.assertIn('REVOKE ALL ON DATABASE :"litellm_db" FROM PUBLIC', source)
        self.assertNotIn("set -x", "\n".join(x for x in source.splitlines() if not x.startswith("#")))


if __name__ == "__main__":
    unittest.main()
