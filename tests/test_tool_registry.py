import unittest
from unittest.mock import Mock

from assistant_lab.tool_registry import ToolRegistry, ToolRegistryError


def tools(*names):
    value = Mock()
    value.definitions = [{"type": "function", "function": {"name": name,
                         "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}
                         for name in names]
    value.execute.return_value = {"ok": True}
    return value


class ToolRegistryTests(unittest.TestCase):
    def test_exact_routing_never_calls_other_toolset(self):
        memory, mcp = tools("remember_note", "recall_notes"), tools("mcp_calc_add")
        registry = ToolRegistry(memory, mcp)
        self.assertEqual(len(registry.definitions), 3)
        self.assertTrue(registry.execute("mcp_calc_add", {"a": 1, "b": 2})["ok"])
        mcp.execute.assert_called_once_with("mcp_calc_add", {"a": 1, "b": 2})
        memory.execute.assert_not_called()
        self.assertFalse(registry.execute("mcp_calc_add_extra", {})["ok"])
        self.assertEqual(mcp.execute.call_count, 1)

    def test_duplicate_or_oversized_catalog_rejected_without_tool_execution(self):
        first, second = tools("same"), tools("same")
        with self.assertRaises(ToolRegistryError):
            ToolRegistry(first, second)
        first.execute.assert_not_called()
        second.execute.assert_not_called()
        with self.assertRaises(ToolRegistryError):
            ToolRegistry(tools(*(f"tool_{n}" for n in range(33))))

    def test_catalog_is_snapshot_and_caller_cannot_mutate_it(self):
        source = tools("initial")
        registry = ToolRegistry(source)
        source.definitions[0]["function"]["name"] = "added_later"
        public = registry.definitions
        public[0]["function"]["parameters"]["properties"]["owner"] = {"type": "string"}
        self.assertEqual(registry.definitions[0]["function"]["name"], "initial")
        self.assertEqual(registry.definitions[0]["function"]["parameters"]["properties"], {})
        self.assertFalse(registry.execute("added_later", {})["ok"])
        source.execute.assert_not_called()

    def test_malformed_catalog_has_safe_error(self):
        for definition in ({"type": "function", "function": {"name": "x bad", "parameters": {}}},
                           {"type": "not-function"},
                           {"type": "function", "function": {"name": "x", "parameters": []}}):
            source = tools()
            source.definitions = [definition]
            with self.assertRaises(ToolRegistryError):
                ToolRegistry(source)
        source = tools("ok")
        source.definitions[0]["function"]["description"] = float("nan")
        with self.assertRaises(ToolRegistryError):
            ToolRegistry(source)

    def test_empty_registry_and_unhashable_unknown_name(self):
        registry = ToolRegistry()
        self.assertEqual(registry.definitions, [])
        self.assertEqual(registry.execute([], {})["error"], "unknown_tool")


if __name__ == "__main__":
    unittest.main()
