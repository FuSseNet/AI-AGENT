"""Loopback-only MCP addition demo: pure arithmetic, no shell/files/network tools."""

from __future__ import annotations

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import socket


VERSION = "2025-11-25"
LIMIT = 32_768
TOOL = {"name": "add", "description": "Сложить два числа. Возвращает сумму a и b.",
        "inputSchema": {"type": "object", "properties": {
            "a": {"type": "number", "minimum": -1e12, "maximum": 1e12},
            "b": {"type": "number", "minimum": -1e12, "maximum": 1e12}},
            "required": ["a", "b"], "additionalProperties": False}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass  # Avoid payloads or credentials in access logs.

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def do_GET(self):
        self._empty(405)

    def _empty(self, status):
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _reply(self, request_id, *, result=None, code=None, message=None):
        output = {"jsonrpc": "2.0", "id": request_id}
        output.update({"error": {"code": code, "message": message}} if code is not None else {"result": result})
        raw = json.dumps(output, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        if self.path != "/mcp":
            self._empty(404)
            return
        allowed_host = {f"127.0.0.1:{self.server.server_port}", f"localhost:{self.server.server_port}"}
        if self.headers.get("Origin") is not None or self.headers.get("Host") not in allowed_host:
            self._empty(403)
            return
        length = self.headers.get("Content-Length", "")
        if (self.headers.get("Transfer-Encoding") or len(length) > 8 or not length.isascii() or not length.isdigit()
                or not 0 < int(length) <= LIMIT):
            self._empty(413)
            return
        if self.headers.get_content_type() != "application/json":
            self._empty(415)
            return
        try:
            raw = self.rfile.read(int(length))
            def constant(_):
                raise ValueError()
            def pairs(items):
                output = {}
                for key, value in items:
                    if key in output:
                        raise ValueError()
                    output[key] = value
                return output
            request = json.loads(raw.decode("utf-8"), parse_constant=constant, object_pairs_hook=pairs)
            if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
                raise ValueError()
        except (ValueError, UnicodeError, RecursionError, socket.timeout, OSError):
            self._empty(400)
            return
        request_id, method, params = request.get("id"), request.get("method"), request.get("params", {})
        if "id" not in request:
            self._empty(202)
            return
        if type(request_id) not in (int, str) or not isinstance(params, dict):
            self._reply(None, code=-32600, message="Invalid request")
        elif method == "initialize":
            if params.get("protocolVersion") != VERSION:
                self._reply(request_id, code=-32602, message="Unsupported protocol version")
            else:
                self._reply(request_id, result={"protocolVersion": VERSION, "capabilities": {"tools": {}},
                    "serverInfo": {"name": "assistant-lab-add-demo", "version": "1.0"}})
        elif method == "tools/list":
            self._reply(request_id, result={"tools": [TOOL]})
        elif method == "tools/call":
            args = params.get("arguments")
            if (params.get("name") != "add" or not isinstance(args, dict) or set(args) != {"a", "b"}
                    or any(type(v) not in (int, float) or not -1e12 <= v <= 1e12 for v in args.values())):
                self._reply(request_id, code=-32602, message="Expected add with numeric a and b within 1e12")
            else:
                total = args["a"] + args["b"]
                self._reply(request_id, result={"content": [{"type": "text", "text": str(total)}],
                                               "structuredContent": {"sum": total}, "isError": False})
        elif method == "ping":
            self._reply(request_id, result={})
        else:
            self._reply(request_id, code=-32601, message="Method not found")


def make_server(port=8765):
    if type(port) is not int or not 0 <= port <= 65535:
        raise ValueError("Invalid port")
    return HTTPServer(("127.0.0.1", port), Handler)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = make_server(args.port)
    print(f"MCP arithmetic demo: http://127.0.0.1:{server.server_port}/mcp", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
