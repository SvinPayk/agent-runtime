"""Controlled Streamable HTTP MCP stub used by S3 Ledger e2e tests.

Serves just enough JSON-RPC for Pydantic AI's MCPToolset: initialize, notifications,
tools/list and tools/call for one write Tool (`stub_write`) and its read-back verifier Tool
(`read_back`). Every write call and side effect is recorded in memory; an optional delay
widens the parallel-call race window.
"""

import argparse
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

type JsonObject = dict[str, object]

STUB_TOOL_NAME = "stub_write"
STUB_READ_TOOL_NAME = "read_back"
SESSION_ID = "s3-mcp-stub-session"
logger = logging.getLogger(__name__)


@dataclass
class McpStubState:
    """Thread-safe record of MCP requests, tool calls and successful side effects."""

    calls: list[JsonObject] = field(default_factory=list[JsonObject])
    read_calls: list[JsonObject] = field(default_factory=list[JsonObject])
    side_effects: list[JsonObject] = field(default_factory=list[JsonObject])
    delay_s: float = 0.0
    read_back_unknown: bool = False
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record_call(self, arguments: JsonObject) -> JsonObject:
        with self.lock:
            self.calls.append(arguments)
            delay = self.delay_s
        return {"arguments": arguments, "delay_s": delay}

    def record_side_effect(self, arguments: JsonObject) -> tuple[int, dict[str, object]]:
        with self.lock:
            self.side_effects.append(arguments)
            effect_id = len(self.side_effects)
        key = arguments.get("key")
        value = arguments.get("value")
        return effect_id, {
            "ok": True,
            "key": key if isinstance(key, str) else "",
            "value": value if isinstance(value, str) else "",
            "effect_id": effect_id,
        }

    def snapshot_calls(self) -> list[JsonObject]:
        with self.lock:
            return list(self.calls)

    def snapshot_read_calls(self) -> list[JsonObject]:
        with self.lock:
            return list(self.read_calls)

    def snapshot_side_effects(self) -> list[JsonObject]:
        with self.lock:
            return list(self.side_effects)

    def read_back(self, arguments: JsonObject) -> tuple[bool, int | None]:
        """Check whether a recorded side effect matches the read-back arguments."""
        key = arguments.get("key")
        value = arguments.get("value")
        with self.lock:
            self.read_calls.append(arguments)
            matches = [
                index
                for index, effect in enumerate(self.side_effects, start=1)
                if effect.get("key") == key and effect.get("value") == value
            ]
        if not matches:
            return False, None
        return True, matches[-1]

    def set_delay(self, delay_s: float) -> None:
        with self.lock:
            self.delay_s = delay_s

    def set_read_back_unknown(self, enabled: bool) -> None:
        """Make read_back return an ambiguous shape without ``found`` while still recording it."""
        with self.lock:
            self.read_back_unknown = enabled

    def is_read_back_unknown(self) -> bool:
        with self.lock:
            return self.read_back_unknown

    def reset(self) -> None:
        with self.lock:
            self.calls.clear()
            self.read_calls.clear()
            self.side_effects.clear()
            self.delay_s = 0.0
            self.read_back_unknown = False


@dataclass
class RunningMcpStub:
    """Handle to a stub MCP server running in a background thread."""

    server: ThreadingHTTPServer
    state: McpStubState
    thread: threading.Thread

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)


def _send_json(
    handler: BaseHTTPRequestHandler,
    status: int,
    payload: JsonObject,
    *,
    headers: dict[str, str] | None = None,
) -> None:
    data = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    for name, value in (headers or {}).items():
        handler.send_header(name, value)
    handler.end_headers()
    handler.wfile.write(data)


def _send_empty(handler: BaseHTTPRequestHandler, status: int) -> None:
    handler.send_response(status)
    handler.send_header("Content-Length", "0")
    handler.end_headers()


def _response(request_id: object, result: JsonObject) -> JsonObject:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _tool_list() -> JsonObject:
    arguments_schema: JsonObject = {
        "type": "object",
        "properties": {
            "key": {"type": "string"},
            "value": {"type": "string"},
        },
        "required": ["key", "value"],
        "additionalProperties": True,
    }
    return {
        "tools": [
            {
                "name": STUB_TOOL_NAME,
                "description": "Controlled write tool that records one side effect per call.",
                "inputSchema": arguments_schema,
            },
            {
                "name": STUB_READ_TOOL_NAME,
                "description": "Read-back tool reporting whether a matching side effect exists.",
                "inputSchema": arguments_schema,
            },
        ]
    }


def _parse_arguments(value: object) -> JsonObject:
    if isinstance(value, dict):
        return cast(JsonObject, value)
    return {}


def _structured_result(request_id: object, structured: JsonObject) -> JsonObject:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "result": {
            "content": [{"type": "text", "text": json.dumps(structured)}],
            "structuredContent": structured,
            "isError": False,
        },
    }


def _handle_tool_call(state: McpStubState, params: JsonObject, request_id: object) -> JsonObject:
    name = params.get("name")
    arguments = _parse_arguments(params.get("arguments"))
    if name == STUB_TOOL_NAME:
        recorded = state.record_call(arguments)
        delay_s = recorded["delay_s"]
        if isinstance(delay_s, (int, float)) and delay_s > 0:
            time.sleep(float(delay_s))
        effect_id, structured = state.record_side_effect(arguments)
        del effect_id
        return _structured_result(request_id, structured)
    if name == STUB_READ_TOOL_NAME:
        found, effect_id = state.read_back(arguments)
        key = arguments.get("key")
        value = arguments.get("value")
        if state.is_read_back_unknown():
            ambiguous: JsonObject = {
                "ambiguous": True,
                "key": key if isinstance(key, str) else "",
                "value": value if isinstance(value, str) else "",
                "effect_id": effect_id,
            }
            return _structured_result(request_id, ambiguous)
        structured: JsonObject = {
            "found": found,
            "key": key if isinstance(key, str) else "",
            "value": value if isinstance(value, str) else "",
            "effect_id": effect_id,
        }
        return _structured_result(request_id, structured)
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": -32602, "message": f"unknown tool {name!r}"},
    }


def _handle_post(state: McpStubState, body: JsonObject, handler: BaseHTTPRequestHandler) -> None:
    method = body.get("method")
    request_id = body.get("id")
    params_value = body.get("params")
    params = cast(JsonObject, params_value) if isinstance(params_value, dict) else {}
    if method == "initialize":
        requested = params.get("protocolVersion")
        protocol = requested if isinstance(requested, str) else "2025-06-18"
        _send_json(
            handler,
            200,
            _response(
                request_id,
                {
                    "protocolVersion": protocol,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "s3-mcp-stub", "version": "1.0.0"},
                },
            ),
            headers={"Mcp-Session-Id": SESSION_ID},
        )
        return
    if isinstance(method, str) and method.startswith("notifications/"):
        _send_empty(handler, 202)
        return
    if method == "tools/list":
        _send_json(handler, 200, _response(request_id, _tool_list()))
        return
    if method == "tools/call":
        _send_json(handler, 200, _handle_tool_call(state, params, request_id))
        return
    if method == "ping":
        _send_json(handler, 200, _response(request_id, {}))
        return
    _send_json(
        handler,
        200,
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32601, "message": f"unsupported method {method!r}"},
        },
    )


def make_handler(state: McpStubState) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to the shared stub state."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            # The client treats 405 as "server offers no server-initiated SSE stream".
            _send_empty(self, 405)

        def do_DELETE(self) -> None:
            _send_empty(self, 200)

        def do_POST(self) -> None:
            length_header = self.headers.get("Content-Length", "0")
            raw = self.rfile.read(int(length_header))
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                _send_json(
                    self,
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": "bad JSON"},
                    },
                )
                return
            if not isinstance(parsed, dict):
                _send_json(
                    self,
                    400,
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "JSON object expected"},
                    },
                )
                return
            _handle_post(state, cast(JsonObject, parsed), self)

    return Handler


def start_mcp_stub(host: str = "0.0.0.0", port: int = 18091) -> RunningMcpStub:
    """Start the controlled MCP stub in a background daemon thread."""
    state = McpStubState()
    server = ThreadingHTTPServer((host, port), make_handler(state))
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    thread.start()
    return RunningMcpStub(server=server, state=state, thread=thread)


def main() -> None:
    """Run the stub in the foreground for manual e2e checks."""
    parser = argparse.ArgumentParser(description="Controlled Streamable HTTP MCP stub")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18091)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    stub = start_mcp_stub(host=str(args.host), port=int(args.port))
    logger.info("MCP stub listening on http://%s:%s/mcp", args.host, stub.port)
    try:
        stub.thread.join()
    except KeyboardInterrupt:
        stub.stop()


if __name__ == "__main__":
    main()
