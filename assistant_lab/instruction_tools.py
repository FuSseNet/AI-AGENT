"""Attach scoped workspace rules without granting new capabilities."""
from __future__ import annotations

from .instructions import InstructionResolver, InstructionError


class InstructionTools:
    def __init__(self, tools, workspace):
        self.tools = tools
        self.resolver = InstructionResolver(workspace)
        self._seen: set[str] = set()

    @property
    def definitions(self):
        return self.tools.definitions

    def execute(self, name: str, arguments: dict) -> dict:
        instructions = ""
        if name == "read_file" and str(arguments.get("path", "")).startswith("/work/"):
            arguments = {**arguments, "path": arguments["path"][6:]}
        if name == "read_file" and str(arguments.get("path", "")).startswith("/inputs/"):
            return self.tools.execute(name, arguments)
        if name in {"read_file", "write_file", "patch_file", "list_directory"}:
            try:
                instructions = self.resolver.render(arguments.get("path", "."),
                                                    is_directory=name == "list_directory")
            except (InstructionError, OSError):
                return {"ok": False, "error": "workspace_instructions_unavailable"}
            if instructions and name in {"write_file", "patch_file"} and instructions not in self._seen:
                self._seen.add(instructions)
                return {"ok": False, "error": "read_instructions_before_edit",
                        "instructions": instructions,
                        "message": "Сначала учти эти правила выбранного пути; файл ещё не изменён."}
            if instructions:
                self._seen.add(instructions)
        result = self.tools.execute(name, arguments)
        if isinstance(result, dict) and instructions:
            result = {**result, "workspace_instructions": instructions}
        return result
