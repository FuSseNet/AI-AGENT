"""Bounded MCP 2025-11-25 tools profile; no subprocess launcher or sampling."""

from __future__ import annotations

from copy import deepcopy
import json
import math
import queue
import re
import socket
import threading
import time
from typing import BinaryIO, Protocol
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


PROTOCOL_VERSION = "2025-11-25"
MAX_BYTES = 65_536
MAX_TOOLS = 32
_TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}\Z")
_NAMESPACE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,15}\Z")


class MCPError(RuntimeError):
    """Only application-authored messages; never raw server or transport errors."""


def _encoded(value: object) -> bytes:
    try:
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, RecursionError, UnicodeError):
        raise MCPError("MCP: некорректный JSON.") from None
    if len(raw) > MAX_BYTES:
        raise MCPError("MCP: превышен лимит сообщения 64 КиБ.")
    return raw


def _decoded(raw: bytes) -> dict:
    if len(raw) > MAX_BYTES:
        raise MCPError("MCP: превышен лимит сообщения 64 КиБ.")
    try:
        def constant(_):
            raise ValueError()
        def pairs(items):
            result = {}
            for key, value in items:
                if key in result:
                    raise ValueError()
                result[key] = value
            return result
        obj = json.loads(raw.decode("utf-8"), parse_constant=constant, object_pairs_hook=pairs)
    except (UnicodeError, ValueError, RecursionError):
        raise MCPError("MCP: сервер вернул некорректный JSON.") from None
    if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0":
        raise MCPError("MCP: неверный формат JSON-RPC.")
    return obj


class Transport(Protocol):
    def send(self, message: dict) -> None: ...
    def receive(self) -> dict: ...


class StreamTransport:
    """Already authorized binary streams. A single daemon reader bounds waiting.

    On timeout the connection becomes unusable; the caller must close the owned
    streams/process. This class never creates, kills or retries a process.
    """

    def __init__(self, reader: BinaryIO, writer: BinaryIO, *, timeout: float = 30):
        if not 0 < timeout <= 60:
            raise ValueError("MCP timeout must be within (0, 60].")
        self.reader, self.writer, self.timeout = reader, writer, timeout
        self._queue: queue.Queue = queue.Queue(maxsize=32)
        self._started = False
        self._failed = False

    def _read(self):
        try:
            while not self._failed:
                raw = self.reader.readline(MAX_BYTES + 2)
                if not raw or len(raw) > MAX_BYTES + 1 or not raw.endswith(b"\n"):
                    raise MCPError("MCP: поток закрыт или превышен лимит строки.")
                self._queue.put_nowait(_decoded(raw[:-1]))
        except Exception:
            self._failed = True
            try:
                self._queue.put_nowait(MCPError("MCP: ошибка входного потока."))
            except queue.Full:
                pass

    def send(self, message: dict) -> None:
        if self._failed:
            raise MCPError("MCP: соединение закрыто.")
        raw = _encoded(message) + b"\n"
        done: queue.Queue = queue.Queue(maxsize=1)
        def write():
            try:
                written = self.writer.write(raw)
                if written != len(raw):
                    raise OSError()
                self.writer.flush()
                done.put_nowait(True)
            except Exception:
                done.put_nowait(False)
        try:
            threading.Thread(target=write, daemon=True, name="mcp-writer").start()
            if not done.get(timeout=self.timeout):
                raise OSError()
            if not self._started:
                self._started = True
                threading.Thread(target=self._read, daemon=True, name="mcp-reader").start()
        except Exception:
            self._failed = True
            raise MCPError("MCP: ошибка выходного потока.") from None

    def receive(self) -> dict:
        try:
            item = self._queue.get(timeout=self.timeout)
        except queue.Empty:
            self._failed = True
            raise MCPError("MCP: истекло время ожидания потока.") from None
        if isinstance(item, Exception):
            raise item
        return item


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise MCPError("MCP: HTTP-перенаправления запрещены.")


class HTTPTransport:
    """Explicit endpoint allowlist, JSON/SSE POST responses, no GET/reconnect."""

    def __init__(self, endpoint: str, *, allowed_endpoints: tuple[str, ...],
                 api_key: str = "", timeout: float = 30):
        if (not isinstance(allowed_endpoints, tuple) or not all(isinstance(url, str) for url in allowed_endpoints)
                or not isinstance(endpoint, str) or endpoint not in allowed_endpoints):
            raise ValueError("MCP endpoint must be explicitly allowlisted.")
        try:
            url = urlsplit(endpoint)
            valid = (url.scheme == "https" or url.scheme == "http" and url.hostname in
                     {"127.0.0.1", "localhost", "::1"})
            if (not valid or not url.hostname or url.username or url.password or url.query or url.fragment
                    or any(ord(c) < 33 for c in endpoint) or not 0 < timeout <= 60):
                raise ValueError()
            _ = url.port
        except (ValueError, TypeError):
            raise ValueError("Invalid MCP endpoint or timeout.") from None
        if not isinstance(api_key, str) or any(ord(c) < 32 or ord(c) == 127 for c in api_key):
            raise ValueError("Invalid MCP credential.")
        self.endpoint, self._api_key, self.timeout = endpoint, api_key, timeout
        self._session = None
        self._messages: list[dict] = []
        self._opener = build_opener(ProxyHandler({}), _NoRedirect())

    def send(self, message: dict) -> None:
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL_VERSION}
        if self._api_key:
            headers["Authorization"] = "Bearer " + self._api_key
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        request = Request(self.endpoint, data=_encoded(message), headers=headers, method="POST")
        deadline = time.monotonic() + self.timeout
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                # Never dump headers or error bodies, which may contain secrets.
                raw = bytearray()
                while True:
                    chunk = response.read1(min(8192, MAX_BYTES + 1 - len(raw)))
                    if not chunk:
                        break
                    raw.extend(chunk)
                    if len(raw) > MAX_BYTES or time.monotonic() > deadline:
                        raise MCPError("MCP: превышен лимит HTTP-ответа или времени.")
                if "id" not in message:
                    if response.status != 202 or raw:
                        raise MCPError("MCP: неверный ответ на уведомление.")
                    return
                if response.status != 200:
                    raise MCPError("MCP: неожиданный статус HTTP-ответа.")
                session = response.headers.get("Mcp-Session-Id")
                if session is not None:
                    if (not 1 <= len(session) <= 256
                            or any(not 0x21 <= ord(c) <= 0x7e for c in session)):
                        raise MCPError("MCP: некорректная HTTP-сессия.")
                    if message.get("method") == "initialize":
                        self._session = session
                    elif session != self._session:
                        raise MCPError("MCP: сервер изменил HTTP-сессию.")
                content_type = response.headers.get_content_type()
                if content_type == "application/json":
                    messages = [_decoded(bytes(raw))]
                elif content_type == "text/event-stream":
                    messages = self._sse(bytes(raw))
                else:
                    raise MCPError("MCP: неподдерживаемый тип HTTP-ответа.")
                if len(self._messages) + len(messages) > 32:
                    raise MCPError("MCP: слишком много сообщений сервера.")
                self._messages.extend(messages)
        except HTTPError as error:
            status = error.code
            error.close()
            raise MCPError(f"MCP: HTTP {status}.") from None
        except (URLError, OSError, socket.timeout, TimeoutError):
            raise MCPError("MCP: HTTP-сервер недоступен или истекло время ожидания.") from None

    @staticmethod
    def _sse(raw: bytes) -> list[dict]:
        messages, data = [], []
        for line in raw.replace(b"\r\n", b"\n").split(b"\n"):
            if line == b"":
                if data and b"\n".join(data).strip():
                    messages.append(_decoded(b"\n".join(data)))
                data = []
            elif line.startswith(b"data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(b" ") else value)
            elif line.startswith((b"id:", b"retry:")):
                # One completed POST stream only; reconnect/replay could duplicate side effects.
                continue
        if data:
            raise MCPError("MCP: незавершённое SSE-событие.")
        if not messages or len(messages) > 32:
            raise MCPError("MCP: пустой или слишком длинный SSE-поток.")
        return messages

    def receive(self) -> dict:
        if not self._messages:
            raise MCPError("MCP: сервер не завершил запрос в одном HTTP-ответе.")
        return self._messages.pop(0)


_KEYWORDS = {"type", "properties", "required", "additionalProperties", "items", "enum",
             "description", "title", "default", "minLength", "maxLength", "minimum", "maximum",
             "minItems", "maxItems", "$schema"}
_TYPES = {"object", "array", "string", "integer", "number", "boolean", "null"}


def _schema(schema: dict, depth: int = 0) -> None:
    if (depth > 8 or not isinstance(schema, dict) or set(schema) - _KEYWORDS
            or not isinstance(schema.get("type"), str) or schema["type"] not in _TYPES):
        raise MCPError("MCP: схема инструмента не поддерживается выбранным профилем.")
    if "$schema" in schema and schema["$schema"] != "https://json-schema.org/draft/2020-12/schema":
        raise MCPError("MCP: неподдерживаемая версия JSON Schema.")
    for key in ("description", "title"):
        if key in schema and not isinstance(schema[key], str):
            raise MCPError("MCP: некорректная схема инструмента.")
    if "enum" in schema and (not isinstance(schema["enum"], list) or not schema["enum"]):
        raise MCPError("MCP: некорректный enum.")
    for key in ("minLength", "maxLength", "minItems", "maxItems"):
        if key in schema and (type(schema[key]) is not int or schema[key] < 0):
            raise MCPError("MCP: некорректное ограничение схемы.")
    for key in ("minimum", "maximum"):
        if key in schema and (type(schema[key]) not in (int, float)
                              or type(schema[key]) is float and not math.isfinite(schema[key])):
            raise MCPError("MCP: некорректное ограничение схемы.")
    if schema["type"] == "object":
        properties, required = schema.get("properties", {}), schema.get("required", [])
        if (not isinstance(properties, dict) or len(properties) > 64
                or not all(isinstance(k, str) for k in properties)
                or not isinstance(required, list) or not all(isinstance(k, str) for k in required)
                or len(set(required)) != len(required) or set(required) - properties.keys()
                or type(schema.get("additionalProperties", True)) is not bool):
            raise MCPError("MCP: некорректная схема объекта.")
        for child in properties.values():
            _schema(child, depth + 1)
    if schema["type"] == "array":
        if "items" not in schema:
            raise MCPError("MCP: схема массива должна описывать items.")
        _schema(schema["items"], depth + 1)


def _arguments(value, schema: dict, depth: int = 0) -> None:
    kind = schema["type"]
    valid = {"object": isinstance(value, dict), "array": isinstance(value, list),
             "string": isinstance(value, str), "integer": type(value) is int,
             "number": type(value) in (int, float), "boolean": type(value) is bool,
             "null": value is None}[kind]
    if not valid or depth > 16:
        raise MCPError("MCP: аргументы не соответствуют схеме.")
    if "enum" in schema and not any(type(v) is type(value) and v == value for v in schema["enum"]):
        raise MCPError("MCP: значение отсутствует в enum.")
    if kind == "object":
        properties = schema.get("properties", {})
        if (set(schema.get("required", [])) - value.keys() or
                not schema.get("additionalProperties", True) and value.keys() - properties.keys()):
            raise MCPError("MCP: неизвестные или отсутствующие аргументы.")
        for key in value.keys() & properties.keys():
            _arguments(value[key], properties[key], depth + 1)
    elif kind == "array":
        if not schema.get("minItems", 0) <= len(value) <= schema.get("maxItems", MAX_BYTES):
            raise MCPError("MCP: длина массива вне ограничений.")
        for item in value:
            _arguments(item, schema["items"], depth + 1)
    elif kind == "string":
        if not schema.get("minLength", 0) <= len(value) <= schema.get("maxLength", MAX_BYTES):
            raise MCPError("MCP: длина строки вне ограничений.")
    elif kind in {"number", "integer"}:
        if (type(value) is float and not math.isfinite(value) or value < schema.get("minimum", -math.inf)
                or value > schema.get("maximum", math.inf)):
            raise MCPError("MCP: число вне ограничений.")


class MCPClient:
    """One connection, serial requests, explicit tool grants, immutable catalog."""

    def __init__(self, transport: Transport, *, allowed_tools: tuple[str, ...]):
        if (not isinstance(allowed_tools, tuple) or len(allowed_tools) > MAX_TOOLS
                or not all(isinstance(n, str) and _TOOL.fullmatch(n) for n in allowed_tools)
                or len(set(allowed_tools)) != len(allowed_tools)):
            raise ValueError("MCP tools require an explicit bounded tuple allowlist.")
        self.transport, self.allowed_tools = transport, allowed_tools
        self._id, self._initialized = 0, False
        self._catalog: dict[str, dict] = {}
        self._lock = threading.RLock()

    def _request(self, method: str, params: dict) -> dict:
        self._id += 1
        request_id = self._id
        deadline = time.monotonic() + getattr(self.transport, "timeout", 30)
        self.transport.send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
        for _ in range(32):
            if time.monotonic() > deadline:
                raise MCPError("MCP: истекло время выполнения запроса.")
            message = self.transport.receive()
            if time.monotonic() > deadline:
                raise MCPError("MCP: истекло время выполнения запроса.")
            _encoded(message)
            if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
                raise MCPError("MCP: неверное сообщение сервера.")
            if "method" in message:
                # No advertised roots, sampling, elicitation or permission extension.
                if "id" in message:
                    server_id = message["id"]
                    if type(server_id) not in (str, int):
                        raise MCPError("MCP: некорректный идентификатор запроса.")
                    self.transport.send({"jsonrpc": "2.0", "id": server_id,
                                         "error": {"code": -32601, "message": "Client capability not available"}})
                continue
            if type(message.get("id")) is not int or message["id"] != request_id:
                raise MCPError("MCP: ответ не соответствует запросу.")
            if "error" in message:
                raise MCPError("MCP: сервер отклонил запрос.")
            if not isinstance(message.get("result"), dict):
                raise MCPError("MCP: результат должен быть объектом.")
            return message["result"]
        raise MCPError("MCP: превышен лимит промежуточных сообщений.")

    def initialize(self) -> None:
        with self._lock:
            if self._initialized:
                return
            result = self._request("initialize", {"protocolVersion": PROTOCOL_VERSION,
                "capabilities": {}, "clientInfo": {"name": "assistant-lab", "version": "0.1.0"}})
            capabilities = result.get("capabilities")
            if (result.get("protocolVersion") != PROTOCOL_VERSION or not isinstance(capabilities, dict)
                    or not isinstance(capabilities.get("tools"), dict)
                    or not isinstance(result.get("serverInfo"), dict)):
                raise MCPError("MCP: несовместимая версия или отсутствует capability tools.")
            # Optional server instructions are deliberately not imported as policy.
            self.transport.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            self._initialized = True

    def list_tools(self) -> list[dict]:
        with self._lock:
            self.initialize()
            catalog, cursor, seen_cursors, count = {}, None, set(), 0
            for _ in range(8):
                result = self._request("tools/list", {"cursor": cursor} if cursor else {})
                tools = result.get("tools")
                if not isinstance(tools, list):
                    raise MCPError("MCP: некорректный каталог инструментов.")
                count += len(tools)
                if count > MAX_TOOLS:
                    raise MCPError("MCP: превышен лимит каталога инструментов.")
                for tool in tools:
                    if not isinstance(tool, dict) or not isinstance(tool.get("name"), str) or not _TOOL.fullmatch(tool["name"]):
                        raise MCPError("MCP: некорректное имя инструмента.")
                    name = tool["name"]
                    if name in catalog:
                        raise MCPError("MCP: повторное имя инструмента.")
                    # Ignore grants and annotations offered by the server.
                    catalog[name] = tool
                cursor = result.get("nextCursor")
                if cursor is None:
                    break
                if not isinstance(cursor, str) or not 1 <= len(cursor) <= 1024 or cursor in seen_cursors:
                    raise MCPError("MCP: некорректная пагинация.")
                seen_cursors.add(cursor)
            else:
                raise MCPError("MCP: превышен лимит страниц каталога.")
            selected = {}
            for name in self.allowed_tools:
                if name not in catalog:
                    raise MCPError("MCP: разрешённый инструмент отсутствует на сервере.")
                tool = catalog[name]
                schema, description = tool.get("inputSchema"), tool.get("description", "")
                execution = tool.get("execution", {})
                if (not isinstance(schema, dict) or schema.get("type") != "object"
                        or not isinstance(description, str) or len(description.encode("utf-8")) > 2048
                        or not isinstance(execution, dict) or execution.get("taskSupport") == "required"):
                    raise MCPError("MCP: неподдерживаемое описание инструмента.")
                _schema(schema)
                selected[name] = {"name": name, "description": description, "inputSchema": deepcopy(schema)}
            self._catalog = selected
            return deepcopy(list(selected.values()))

    def call_tool(self, name: str, arguments: dict) -> dict:
        with self._lock:
            if name not in self._catalog:
                raise MCPError("MCP: инструмент не разрешён или каталог не загружен.")
            if not isinstance(arguments, dict):
                raise MCPError("MCP: аргументы должны быть объектом.")
            _encoded(arguments)
            _arguments(arguments, self._catalog[name]["inputSchema"])
            result = self._request("tools/call", {"name": name, "arguments": arguments})
            content, is_error = result.get("content", []), result.get("isError", False)
            if not isinstance(content, list) or type(is_error) is not bool:
                raise MCPError("MCP: некорректный результат инструмента.")
            clean = []
            for item in content:
                if not isinstance(item, dict) or item.get("type") != "text" or not isinstance(item.get("text"), str):
                    raise MCPError("MCP: этот профиль принимает только текстовые результаты.")
                clean.append({"type": "text", "text": item["text"]})
            output = {"ok": not is_error, "content": clean}
            if "structuredContent" in result:
                if not isinstance(result["structuredContent"], dict):
                    raise MCPError("MCP: structuredContent должен быть объектом.")
                output["structured_content"] = result["structuredContent"]
            _encoded(output)
            return output


class MCPToolSet:
    def __init__(self, client: MCPClient, namespace: str):
        if not isinstance(namespace, str) or not _NAMESPACE.fullmatch(namespace):
            raise ValueError("Invalid MCP namespace.")
        self.client, self._definitions, self._names = client, [], {}
        for tool in client.list_tools():
            name = "mcp_" + namespace + "_" + tool["name"]
            if len(name) > 64:
                raise MCPError("MCP: имя с namespace превышает 64 символа.")
            self._names[name] = tool["name"]
            self._definitions.append({"type": "function", "function": {"name": name,
                "description": tool["description"], "parameters": tool["inputSchema"]}})

    @property
    def definitions(self) -> list[dict]:
        return deepcopy(self._definitions)

    def execute(self, name: str, arguments: dict) -> dict:
        if name not in self._names:
            return {"ok": False, "error": "unknown_tool", "message": "MCP: инструмент недоступен."}
        try:
            return self.client.call_tool(self._names[name], arguments)
        except MCPError as error:
            return {"ok": False, "error": "mcp_failed", "message": str(error)}
        except Exception:
            return {"ok": False, "error": "mcp_failed", "message": "MCP: некорректный ответ сервера."}
