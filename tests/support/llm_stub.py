"""Scripted OpenAI-compatible Chat Completions stub for deterministic e2e tests.

Implements just enough of POST /chat/completions for Pydantic AI's DeepSeekChatModel:
turn 1 lists and searches /data, turn 2 reads /data/books.md through the real MCP
filesystem server, turn 3 returns a valid notes result via the final_result output tool.
Task markers select deterministic retry, invalid-output and minimal-schema scripts.

Run standalone for manual checks:
    uv run python -m tests.support.llm_stub --host 0.0.0.0 --port 18089
"""

import argparse
import json
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast
from uuid import uuid4

type JsonObject = dict[str, object]

REPORT_ARGS: JsonObject = {
    "summary": "The notes cover books, travel, recipes, films, hiking and coffee.",
    "entities": ["Dune", "Lisbon", "Borscht"],
    "observations": [
        "Dune by Frank Herbert is a landmark of science fiction.",
        "Lisbon is best visited in spring.",
        "Borscht is a beetroot soup popular in Eastern Europe.",
    ],
    "sources": [
        {
            "file": "/data/books.md",
            "quote": "Dune by Frank Herbert is a landmark of science fiction.",
        }
    ],
}

MINIMAL_ARGS: JsonObject = {
    "answer": "MINIMAL_OUTPUT: handled by the minimal Agent Profile.",
    "confidence": 0.9,
}

INVALID_FINAL_ARGS: JsonObject = {"unexpected": "invalid output shape"}

PROMPT_TOKENS = 100
COMPLETION_TOKENS = 20


@dataclass
class StubState:
    """Thread-safe record of requests received by the scripted LLM stub."""

    requests: list[JsonObject] = field(default_factory=list[JsonObject])
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, body: JsonObject) -> None:
        with self.lock:
            self.requests.append(body)

    def snapshot(self) -> list[JsonObject]:
        with self.lock:
            return list(self.requests)

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()


@dataclass
class RunningStub:
    """Handle to a stub server running in a background thread."""

    server: ThreadingHTTPServer
    state: StubState
    thread: threading.Thread

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)


def _assistant_turns(body: JsonObject) -> int:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return 0
    turns = 0
    for item in cast(list[object], messages):
        if isinstance(item, dict) and cast(JsonObject, item).get("role") == "assistant":
            turns += 1
    return turns


def _conversation_contains(body: JsonObject, marker: str) -> bool:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for item in cast(list[object], messages):
        if not isinstance(item, dict):
            continue
        content = cast(JsonObject, item).get("content")
        if isinstance(content, str) and marker in content:
            return True
    return False


def _completion_with_tool_calls(calls: list[tuple[str, str, JsonObject]], model: str) -> JsonObject:
    tool_calls: list[JsonObject] = [
        {
            "id": call_id,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }
        for call_id, name, args in calls
    ]
    return {
        "id": f"chatcmpl-{uuid4().hex}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": None, "tool_calls": tool_calls},
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {
            "prompt_tokens": PROMPT_TOKENS,
            "completion_tokens": COMPLETION_TOKENS,
            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
        },
    }


def _completion_text(text: str, model: str) -> JsonObject:
    return {
        "id": f"chatcmpl-{uuid4().hex}",
        "object": "chat.completion",
        "created": 0,
        "model": model,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": PROMPT_TOKENS,
            "completion_tokens": COMPLETION_TOKENS,
            "total_tokens": PROMPT_TOKENS + COMPLETION_TOKENS,
        },
    }


def scripted_completion(body: JsonObject) -> JsonObject:
    """Return a deterministic completion for the current conversation turn."""
    raw_model = body.get("model")
    model = raw_model if isinstance(raw_model, str) else "deepseek-flash"
    if _conversation_contains(body, "FORCE_TEXT"):
        return _completion_text("Here is a free-form answer instead of a result.", model)

    turns = _assistant_turns(body)
    if _conversation_contains(body, "MINIMAL_OUTPUT"):
        return _completion_with_tool_calls([("call_final", "final_result", MINIMAL_ARGS)], model)
    if _conversation_contains(body, "INVALID_OUTPUT"):
        return _completion_with_tool_calls(
            [("call_final", "final_result", INVALID_FINAL_ARGS)], model
        )
    if _conversation_contains(body, "RETRY_OUTPUT"):
        if turns == 0:
            return _completion_with_tool_calls(
                [("call_final", "final_result", INVALID_FINAL_ARGS)], model
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S2_WRITE_APPROVAL"):
        if turns == 0:
            return _completion_with_tool_calls(
                [
                    ("call_s2_search", "search_nodes", {"query": "Dune"}),
                    (
                        "call_s2_create",
                        "create_entities",
                        {
                            "entities": [
                                {
                                    "name": "S2Dune",
                                    "entityType": "book",
                                    "observations": ["S2 observation that must not be written"],
                                }
                            ]
                        },
                    ),
                ],
                model,
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S2_READ"):
        if turns == 0:
            return _completion_with_tool_calls(
                [
                    ("call_s2_graph", "read_graph", {}),
                    ("call_s2_note", "read_text_file", {"path": "/data/books.md"}),
                ],
                model,
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S2_DENIED"):
        if turns == 0:
            return _completion_with_tool_calls(
                [
                    ("call_s2_delete", "delete_entities", {"entityNames": ["Dune"]}),
                    (
                        "call_s2_write_file",
                        "write_file",
                        {"path": "/data/forbidden.md", "content": "no"},
                    ),
                ],
                model,
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S2_NUL_WRITE"):
        if turns == 0:
            return _completion_with_tool_calls(
                [
                    (
                        "call_s2_nul_write",
                        "add_observations",
                        {"observations": [{"entityName": "Dune", "contents": ["nul\u0000byte"]}]},
                    )
                ],
                model,
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)

    if turns == 0:
        return _completion_with_tool_calls(
            [
                ("call_ls", "list_directory", {"path": "/data"}),
                ("call_search", "search_files", {"path": "/data", "pattern": "**/*.md"}),
            ],
            model,
        )
    if turns == 1:
        return _completion_with_tool_calls(
            [("call_read", "read_text_file", {"path": "/data/books.md"})],
            model,
        )
    return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: JsonObject) -> None:
    data = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def make_handler(state: StubState) -> type[BaseHTTPRequestHandler]:
    """Create a request handler bound to the shared stub state."""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/requests":
                _send_json(self, 200, {"requests": state.snapshot()})
                return
            _send_json(self, 200, {"status": "ok"})

        def do_POST(self) -> None:
            length_header = self.headers.get("Content-Length", "0")
            raw = self.rfile.read(int(length_header))
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                _send_json(self, 400, {"error": "invalid JSON"})
                return
            if not isinstance(parsed, dict):
                _send_json(self, 400, {"error": "JSON object expected"})
                return
            body = cast(JsonObject, parsed)
            if self.path in ("/chat/completions", "/v1/chat/completions"):
                state.record(body)
                _send_json(self, 200, scripted_completion(body))
                return
            _send_json(self, 404, {"error": f"unknown path {self.path}"})

    return Handler


def start_stub(host: str = "0.0.0.0", port: int = 18089) -> RunningStub:
    """Start the scripted LLM stub in a background daemon thread."""
    state = StubState()
    server = ThreadingHTTPServer((host, port), make_handler(state))
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    thread.start()
    return RunningStub(server=server, state=state, thread=thread)


def main() -> None:
    """Run the stub in the foreground for manual e2e checks."""
    parser = argparse.ArgumentParser(description="Scripted OpenAI-compatible LLM stub")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18089)
    args = parser.parse_args()
    stub = start_stub(host=str(args.host), port=int(args.port))
    print(f"LLM stub listening on http://{args.host}:{stub.port}", flush=True)
    try:
        stub.thread.join()
    except KeyboardInterrupt:
        stub.stop()


if __name__ == "__main__":
    main()
