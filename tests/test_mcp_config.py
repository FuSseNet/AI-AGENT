"""Operator configuration grants and an actual client -> arithmetic MCP server."""

import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from assistant_lab.mcp import MCPError
from assistant_lab.mcp_config import load_mcp_tools
from examples.mcp_demo_server import make_server


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "mcp.json"
        self.config = {"servers": [{"namespace": "calc", "endpoint": "http://127.0.0.1:8765/mcp",
                                     "allowed_tools": ["add"]}]}

    def write(self, config=None):
        self.path.write_text(json.dumps(self.config if config is None else config), encoding="utf-8")
        return self.path

    def test_strict_config_rejected_before_connection(self):
        cases = [{}, {"servers": [], "other": True}, {"servers": "x"}, {"servers": []},
                 {"servers": [self.config["servers"][0]] * 5}]
        base = self.config["servers"][0]
        cases += [{"servers": [{**base, "api_key": "SECRET"}]},
                  {"servers": [{**base, "allowed_tools": "add"}]},
                  {"servers": [base, base]},
                  {"servers": [{**base, "namespace": "bad space"}]},
                  {"servers": [{**base, "allowed_tools": ["add", "add"]}]},
                  {"servers": [{**base, "endpoint": "http://remote.test/mcp"}]}]
        with patch("assistant_lab.mcp.HTTPTransport.send") as send:
            for config in cases:
                with self.subTest(config=config), self.assertRaises(MCPError) as caught:
                    load_mcp_tools(self.write(config))
                self.assertNotIn("SECRET", str(caught.exception))
            send.assert_not_called()

    def test_external_allowlist_can_narrow_operator_configuration(self):
        with self.assertRaises(MCPError):
            load_mcp_tools(self.write(), allowed_endpoints=("https://other.test/mcp",))

    def test_keys_come_only_from_environment(self):
        self.config["servers"][0]["api_key_env"] = "MCP_TEST_PRIVATE_KEY"
        with patch.dict(os.environ, {}, clear=True), self.assertRaises(MCPError):
            load_mcp_tools(self.write())
        with patch.dict(os.environ, {"MCP_TEST_PRIVATE_KEY": "SECRET\nHEADER"}), self.assertRaises(MCPError) as caught:
            load_mcp_tools(self.write())
        self.assertNotIn("SECRET", str(caught.exception))

    def test_file_limits_duplicate_keys_and_invalid_json(self):
        for raw in (b" " * (32768 + 1), b'{"servers":[],"servers":[]}', b"\xff", b"{bad"):
            self.path.write_bytes(raw)
            with self.assertRaises(MCPError):
                load_mcp_tools(self.path)

    def test_hardlink_rejected(self):
        self.write()
        other = self.path.with_name("other.json")
        try:
            os.link(self.path, other)
        except OSError:
            self.skipTest("Hardlinks unavailable")
        with self.assertRaises(MCPError):
            load_mcp_tools(self.path)

    def test_symlink_rejected_when_available(self):
        self.write()
        link = self.path.with_name("link.json")
        try:
            link.symlink_to(self.path)
        except OSError:
            self.skipTest("Symlinks unavailable")
        with self.assertRaises(MCPError):
            load_mcp_tools(link)

    def test_real_demo_config_catalog_and_call(self):
        server = make_server(0)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/mcp"
            self.config["servers"][0]["endpoint"] = endpoint
            tools = load_mcp_tools(self.write())
            self.assertEqual(tools.definitions[0]["function"]["name"], "mcp_calc_add")
            tools.definitions.clear()
            result = tools.execute("mcp_calc_add", {"a": 19, "b": 23})
            self.assertEqual(result, {"ok": True, "content": [{"type": "text", "text": "42"}],
                                      "structured_content": {"sum": 42}})
            self.assertFalse(tools.execute("mcp_calc_add", {"a": True, "b": 2})["ok"])
            self.assertFalse(tools.execute("mcp_calc_shell", {"command": "dir"})["ok"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
