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
import re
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

S3_REPEAT_ARGS: JsonObject = {"key": "repeat-entity", "value": "S3_REPEAT_SECRET_VALUE"}
S3_PARALLEL_ARGS: JsonObject = {"key": "parallel-entity", "value": "S3_PARALLEL_SECRET_VALUE"}
S3_NUL_ARGS: JsonObject = {"key": "nul-entity", "value": "nul\u0000byte"}
S3_ONCE_ARGS: JsonObject = {"key": "cross-run-entity", "value": "S3_ONCE_SECRET_VALUE"}
S3_RECOVERY_ARGS: JsonObject = {"key": "recovery-entity", "value": "S3_RECOVERY_SECRET_VALUE"}

PROMPT_TOKENS = 100
COMPLETION_TOKENS = 20


@dataclass
class StubState:
    """Thread-safe record of requests received by the scripted LLM stub."""

    requests: list[JsonObject] = field(default_factory=list[JsonObject])
    lock: threading.Lock = field(default_factory=threading.Lock)
    block_marker: str | None = None
    block_min_turns: int = 0
    block_entered: threading.Event = field(default_factory=threading.Event)
    block_release: threading.Event = field(default_factory=threading.Event)

    def record(self, body: JsonObject) -> None:
        with self.lock:
            self.requests.append(body)

    def snapshot(self) -> list[JsonObject]:
        with self.lock:
            return list(self.requests)

    def reset(self) -> None:
        with self.lock:
            self.requests.clear()
            self.block_marker = None
            self.block_min_turns = 0
            self.block_release.set()
        self.block_entered.clear()

    def block_next_response(self, *, marker: str, min_turns: int) -> None:
        """Block the next completion containing marker with at least min_turns assistant turns."""
        with self.lock:
            self.block_entered.clear()
            self.block_release.clear()
            self.block_marker = marker
            self.block_min_turns = min_turns

    def release_blocked_response(self) -> None:
        with self.lock:
            self.block_marker = None
            self.block_release.set()

    def wait_if_blocked(self, body: JsonObject) -> None:
        with self.lock:
            marker = self.block_marker
            min_turns = self.block_min_turns
        if marker is None or _assistant_turns(body) < min_turns:
            return
        if not _conversation_contains(body, marker):
            return
        self.block_entered.set()
        self.block_release.wait(timeout=30.0)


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


_COORDINATE_PATTERN = re.compile(
    r"COORDINATE_DELEGATE(?P<twice>_TWICE)?\s+agent=(?P<agent>[a-z0-9][a-z0-9_-]{0,63})"
    r"\s+task=(?P<task>.+)",
    re.DOTALL,
)


def _message_text(message: JsonObject) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in cast(list[object], content):
            if isinstance(block, dict):
                text = cast(JsonObject, block).get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "\n".join(parts)
    return ""


def _coordination_request(body: JsonObject) -> tuple[str, str, bool] | None:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    for item in cast(list[object], messages):
        if not isinstance(item, dict):
            continue
        message = cast(JsonObject, item)
        if message.get("role") != "user":
            continue
        match = _COORDINATE_PATTERN.search(_message_text(message))
        if match is not None:
            return (
                match.group("agent"),
                match.group("task").strip(),
                match.group("twice") is not None,
            )
    return None


def tool_messages_text(body: JsonObject) -> list[str]:
    """Return the textual content of every tool-result message in the conversation."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    texts: list[str] = []
    for item in cast(list[object], messages):
        if not isinstance(item, dict):
            continue
        message = cast(JsonObject, item)
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if isinstance(content, str):
            texts.append(content)
        elif isinstance(content, dict):
            texts.append(json.dumps(content, ensure_ascii=False))
        else:
            texts.append(_message_text(message))
    return texts


_S4_WRITE_PATTERN = re.compile(r"S4_WRITE(?::(?P<token>[A-Za-z0-9_-]+))?")
_S4_ASK_PATTERN = re.compile(r"S4_ASK(?::(?P<token>[A-Za-z0-9_-]+))?")


def _s4_write_request(body: JsonObject) -> str | None:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    for item in cast(list[object], messages):
        if not isinstance(item, dict):
            continue
        message = cast(JsonObject, item)
        if message.get("role") != "user":
            continue
        match = _S4_WRITE_PATTERN.search(_message_text(message))
        if match is not None:
            return match.group("token") or "default"
    return None


def _s4_ask_request(body: JsonObject) -> str | None:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    for item in cast(list[object], messages):
        if not isinstance(item, dict):
            continue
        message = cast(JsonObject, item)
        if message.get("role") != "user":
            continue
        match = _S4_ASK_PATTERN.search(_message_text(message))
        if match is not None:
            return match.group("token") or "default"
    return None


def _last_tool_text(body: JsonObject) -> str | None:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    for item in reversed(cast(list[object], messages)):
        if not isinstance(item, dict):
            continue
        message = cast(JsonObject, item)
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if isinstance(content, dict):
            return json.dumps(cast(JsonObject, content), ensure_ascii=False)
        text = _message_text(message)
        if not text:
            continue
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError:
            return text
        if isinstance(parsed, str):
            return parsed
        return text
    return None


def _last_tool_result(body: JsonObject) -> JsonObject | None:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return None
    for item in reversed(cast(list[object], messages)):
        if not isinstance(item, dict):
            continue
        message = cast(JsonObject, item)
        if message.get("role") != "tool":
            continue
        content = message.get("content")
        if isinstance(content, dict):
            return cast(JsonObject, content)
        text = _message_text(message)
        if not text:
            continue
        try:
            parsed: object = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return cast(JsonObject, parsed)
    return None


def _coordinator_final_args(agent_id: str, result: JsonObject | None) -> JsonObject:
    if result is None:
        return {
            "delegated_agent_id": agent_id,
            "ok": False,
            "child_status": "error",
            "error_code": "delegate_result_missing",
            "summary": f"Delegation to {agent_id} returned no tool result.",
        }
    status = result.get("status")
    child_status = status if isinstance(status, str) and status.strip() else "error"
    if result.get("ok") is True:
        args: JsonObject = {
            "delegated_agent_id": agent_id,
            "ok": True,
            "child_status": child_status,
            "summary": f"Delegation to {agent_id} completed.",
        }
        raw_output = result.get("output")
        if isinstance(raw_output, dict):
            output = cast(JsonObject, raw_output)
            child_output: JsonObject = {}
            answer = output.get("answer")
            if isinstance(answer, str) and answer.strip():
                child_output["answer"] = answer
            confidence = output.get("confidence")
            if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
                child_output["confidence"] = float(confidence)
            if child_output:
                args["child_output"] = child_output
                if isinstance(answer, str):
                    args["summary"] = f"Delegated to {agent_id}: {answer}"
        return args
    error = result.get("error")
    error_code = "delegation_error"
    if isinstance(error, dict):
        raw_code = cast(JsonObject, error).get("code")
        if isinstance(raw_code, str) and raw_code.strip():
            error_code = raw_code
    return {
        "delegated_agent_id": agent_id,
        "ok": False,
        "child_status": child_status,
        "error_code": error_code,
        "summary": f"Delegation to {agent_id} failed with {error_code}.",
    }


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


def _s4_ask_completion(body: JsonObject, token: str, model: str) -> JsonObject:
    """Script an input-required scenario: ask_human, then finish with the human answer."""
    if _assistant_turns(body) == 0:
        return _completion_with_tool_calls(
            [
                (
                    "call_s4_ask",
                    "ask_human",
                    {"question": f"Which value should be recorded for {token}?"},
                )
            ],
            model,
        )
    answer = _last_tool_text(body) or ""
    report: JsonObject = {
        "summary": f"Human answered {token}: {answer}",
        "entities": [token],
        "observations": [f"Human answer for {token}: {answer}"],
        "sources": [
            {
                "file": "/data/books.md",
                "quote": "Dune by Frank Herbert is a landmark of science fiction.",
            }
        ],
    }
    return _completion_with_tool_calls([("call_s4_ask_final", "final_result", report)], model)


def _s4_write_completion(body: JsonObject, token: str, model: str) -> JsonObject:
    """Script the S4 approval/rejection scenario for one entity token."""
    entity_name = f"S4Entity-{token}"
    create_args: JsonObject = {
        "entities": [
            {
                "name": entity_name,
                "entityType": "note",
                "observations": [f"S4 observation {token}"],
            }
        ]
    }
    denied = any("Отклонено человеком" in text for text in tool_messages_text(body))
    if denied:
        refusal: JsonObject = {
            "summary": f"Запись отклонена человеком; сущность {entity_name} не сохранена.",
            "entities": [entity_name],
            "observations": [f"Запись {entity_name} отклонена человеком и не сохранена."],
            "sources": [
                {
                    "file": "/data/books.md",
                    "quote": "Dune by Frank Herbert is a landmark of science fiction.",
                }
            ],
        }
        return _completion_with_tool_calls(
            [("call_s4_final_refused", "final_result", refusal)], model
        )
    if _assistant_turns(body) == 0:
        return _completion_with_tool_calls(
            [("call_s4_create", "create_entities", create_args)], model
        )
    approved_report: JsonObject = {
        "summary": f"Сущность {entity_name} одобрена и сохранена в графе знаний.",
        "entities": [entity_name],
        "observations": [f"S4 observation {token}"],
        "sources": [
            {
                "file": "/data/books.md",
                "quote": "Dune by Frank Herbert is a landmark of science fiction.",
            }
        ],
    }
    return _completion_with_tool_calls([("call_s4_final", "final_result", approved_report)], model)


def scripted_completion(body: JsonObject) -> JsonObject:
    """Return a deterministic completion for the current conversation turn."""
    raw_model = body.get("model")
    model = raw_model if isinstance(raw_model, str) else "deepseek-flash"
    if _conversation_contains(body, "FORCE_TEXT"):
        return _completion_text("Here is a free-form answer instead of a result.", model)

    turns = _assistant_turns(body)
    coordination = _coordination_request(body)
    if coordination is not None:
        agent_id, child_task, twice = coordination
        delegate_args: JsonObject = {"agent_id": agent_id, "task": child_task}
        if twice:
            delegate_args["idempotency_key"] = "coordinate-twice"
        if turns == 0:
            return _completion_with_tool_calls(
                [("call_delegate", "delegate_to_agent", delegate_args)], model
            )
        if twice and turns == 1:
            return _completion_with_tool_calls(
                [("call_delegate_2", "delegate_to_agent", delegate_args)], model
            )
        return _completion_with_tool_calls(
            [
                (
                    "call_final",
                    "final_result",
                    _coordinator_final_args(agent_id, _last_tool_result(body)),
                )
            ],
            model,
        )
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
    s4_ask_token = _s4_ask_request(body)
    if s4_ask_token is not None:
        return _s4_ask_completion(body, s4_ask_token, model)
    s4_token = _s4_write_request(body)
    if s4_token is not None:
        return _s4_write_completion(body, s4_token, model)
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
    if _conversation_contains(body, "S3_WRITE_REPEAT"):
        if turns == 0:
            return _completion_with_tool_calls(
                [("call_s3_repeat_1", "stub_write", dict(S3_REPEAT_ARGS))], model
            )
        if turns == 1:
            return _completion_with_tool_calls(
                [("call_s3_repeat_2", "stub_write", dict(S3_REPEAT_ARGS))], model
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S3_WRITE_PARALLEL"):
        if turns == 0:
            return _completion_with_tool_calls(
                [
                    ("call_s3_parallel_1", "stub_write", dict(S3_PARALLEL_ARGS)),
                    ("call_s3_parallel_2", "stub_write", dict(S3_PARALLEL_ARGS)),
                ],
                model,
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S3_NUL_WRITE"):
        if turns == 0:
            return _completion_with_tool_calls(
                [("call_s3_nul", "stub_write", dict(S3_NUL_ARGS))], model
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S3_WRITE_ONCE"):
        if turns == 0:
            return _completion_with_tool_calls(
                [("call_s3_once", "stub_write", dict(S3_ONCE_ARGS))], model
            )
        return _completion_with_tool_calls([("call_final", "final_result", REPORT_ARGS)], model)
    if _conversation_contains(body, "S3_WRITE_RECOVERY"):
        if turns == 0:
            return _completion_with_tool_calls(
                [("call_s3_recovery", "stub_write", dict(S3_RECOVERY_ARGS))], model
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
                state.wait_if_blocked(body)
                try:
                    _send_json(self, 200, scripted_completion(body))
                except OSError:
                    return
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
