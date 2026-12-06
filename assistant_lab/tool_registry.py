"""Compose explicitly granted toolsets into one immutable catalog snapshot."""
from __future__ import annotations

from copy import deepcopy
import json
import re


class ToolRegistryError(ValueError):
    pass


class ToolRegistry:
    def __init__(self, *toolsets):
        self._catalog: list[dict] = []
        self._routes: dict[str, object] = {}
        try:
            for toolset in toolsets:
                definitions = toolset.definitions
                if not isinstance(definitions, list) or not callable(toolset.execute):
                    raise ValueError()
                for definition in definitions:
                    if not isinstance(definition, dict) or definition.get("type") != "function":
                        raise ValueError()
                    function = definition.get("function")
                    if not isinstance(function, dict):
                        raise ValueError()
                    name = function.get("name")
                    if (not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.:-]{0,63}", name)
                            or not isinstance(function.get("parameters"), dict)):
                        raise ValueError()
                    if name in self._routes:
                        raise ToolRegistryError("Конфликт имён инструментов.")
                    self._routes[name] = toolset
                    self._catalog.append(deepcopy(definition))
            if len(self._catalog) > 32:
                raise ToolRegistryError("Каталог ограничен 32 инструментами.")
            json.dumps(self._catalog, ensure_ascii=False, allow_nan=False)
        except ToolRegistryError:
            raise
        except Exception:
            raise ToolRegistryError("Некорректное описание инструментов.") from None

    @property
    def definitions(self) -> list[dict]:
        return deepcopy(self._catalog)

    def execute(self, name: str, arguments: dict) -> dict:
        if not isinstance(name, str) or name not in self._routes:
            return {"ok": False, "error": "unknown_tool"}
        return self._routes[name].execute(name, arguments)
