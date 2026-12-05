"""Read operator-owned MCP grants; no configuration supplied by a model."""

from __future__ import annotations

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import stat

from .mcp import HTTPTransport, MAX_TOOLS, MCPClient, MCPError, MCPToolSet, _NAMESPACE, _TOOL


_LIMIT = 32 * 1024
_ENV = re.compile(r"[A-Z][A-Z0-9_]{0,127}\Z")


def _read(path: Path) -> dict:
    try:
        path = Path(os.path.abspath(path))
        for component in [*reversed(path.parents), path]:
            info = component.lstat()
            if (stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400
                    or component != path and not stat.S_ISDIR(info.st_mode)):
                raise MCPError("MCP: ссылки и reparse points в пути конфига запрещены.")
        before = path.lstat()
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1 or before.st_size > _LIMIT:
            raise MCPError("MCP: нужен обычный конфиг без hardlink размером до 32 КиБ.")
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(fd, "rb") as file:
            opened = os.fstat(file.fileno())
            if ((opened.st_ino, opened.st_dev) != (before.st_ino, before.st_dev)
                    or not stat.S_ISREG(opened.st_mode) or opened.st_nlink != 1
                    or getattr(opened, "st_file_attributes", 0) & 0x400):
                raise MCPError("MCP: конфиг изменился при открытии.")
            data = file.read(_LIMIT + 1)
            after = os.fstat(file.fileno())
        current = path.lstat()
        if (len(data) > _LIMIT or (after.st_size, after.st_mtime_ns) != (opened.st_size, opened.st_mtime_ns)
                or (current.st_ino, current.st_dev, current.st_nlink) != (before.st_ino, before.st_dev, 1)):
            raise MCPError("MCP: конфиг изменился при чтении или превышает лимит.")
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError()
                result[key] = value
            return result
        def constant(_):
            raise ValueError()
        return json.loads(data.decode("utf-8-sig"), object_pairs_hook=pairs, parse_constant=constant)
    except MCPError:
        raise
    except (OSError, ValueError, UnicodeError, RecursionError, TypeError):
        raise MCPError("MCP: не удалось прочитать корректный JSON-конфиг.") from None


class CompositeMCPToolSet:
    def __init__(self, toolsets: list[MCPToolSet]):
        self._definitions, self._by_name = [], {}
        for toolset in toolsets:
            for definition in toolset.definitions:
                name = definition["function"]["name"]
                if name in self._by_name:
                    raise MCPError("MCP: конфликт имён инструментов.")
                self._by_name[name] = toolset
                self._definitions.append(definition)
        if len(self._definitions) > MAX_TOOLS:
            raise MCPError("MCP: общий каталог превышает 32 инструмента.")

    @property
    def definitions(self) -> list[dict]:
        return deepcopy(self._definitions)

    def execute(self, name: str, arguments: dict) -> dict:
        toolset = self._by_name.get(name)
        if toolset is None:
            return {"ok": False, "error": "unknown_tool", "message": "MCP: инструмент недоступен."}
        return toolset.execute(name, arguments)


def load_mcp_tools(path: str | Path, allowed_endpoints: tuple[str, ...] | None = None) -> CompositeMCPToolSet:
    """The JSON file is an explicit operator grant, not workspace instructions.

    Optional allowed_endpoints narrows the grants further. No config, key or
    server discovery happens implicitly; all structural checks precede I/O.
    """
    config = _read(Path(path))
    if not isinstance(config, dict) or set(config) != {"servers"}:
        raise MCPError("MCP: корневой объект должен содержать только servers.")
    servers = config["servers"]
    if not isinstance(servers, list) or not 1 <= len(servers) <= 4:
        raise MCPError("MCP: допустимо от 1 до 4 серверов.")
    prepared, namespaces, names, count = [], set(), set(), 0
    for server in servers:
        required = {"namespace", "endpoint", "allowed_tools"}
        if (not isinstance(server, dict) or not required <= server.keys()
                or set(server) - required - {"api_key_env"}):
            raise MCPError("MCP: неизвестные или отсутствующие поля сервера.")
        namespace, endpoint, tools = server["namespace"], server["endpoint"], server["allowed_tools"]
        if (not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace) or namespace in namespaces
                or not isinstance(endpoint, str) or len(endpoint) > 2048
                or not isinstance(tools, list) or len(tools) > MAX_TOOLS
                or not all(isinstance(n, str) and _TOOL.fullmatch(n) for n in tools)
                or len(set(tools)) != len(tools)):
            raise MCPError("MCP: некорректный namespace, endpoint или список разрешений.")
        namespaces.add(namespace)
        count += len(tools)
        if count > MAX_TOOLS:
            raise MCPError("MCP: разрешено не более 32 инструментов суммарно.")
        for name in tools:
            full = "mcp_" + namespace + "_" + name
            if len(full) > 64 or full in names:
                raise MCPError("MCP: конфликт или чрезмерная длина имён инструментов.")
            names.add(full)
        key = ""
        if "api_key_env" in server:
            env = server["api_key_env"]
            if not isinstance(env, str) or not _ENV.fullmatch(env):
                raise MCPError("MCP: некорректное имя переменной ключа.")
            key = os.environ.get(env, "")
            if not key:
                raise MCPError("MCP: указанная переменная ключа не задана.")
        try:
            transport = HTTPTransport(endpoint, allowed_endpoints=(endpoint,) if allowed_endpoints is None else allowed_endpoints,
                                      api_key=key)
        except ValueError:
            raise MCPError("MCP: адрес или ключ сервера не прошёл проверку.") from None
        prepared.append((namespace, MCPClient(transport, allowed_tools=tuple(tools))))
    return CompositeMCPToolSet([MCPToolSet(client, namespace) for namespace, client in prepared])
