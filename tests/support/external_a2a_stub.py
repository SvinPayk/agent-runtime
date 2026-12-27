"""Fake external A2A 1.0 HTTP agent used by coordinator e2e tests.

Serves an Agent Card at /.well-known/agent-card.json and JSON-RPC SendMessage at /a2a.
The advertised RPC URL defaults to host.docker.internal:<port>/a2a so containers can call it.
"""

import argparse
import json
import threading
from collections.abc import Mapping
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import cast

type JsonObject = dict[str, object]


@dataclass
class ExternalA2AState:
    base_url: str = ""
    requests: list[JsonObject] = field(default_factory=list[JsonObject])
    card_requests: int = 0
    lock: threading.Lock = field(default_factory=threading.Lock)

    def record(self, body: JsonObject) -> None:
        with self.lock:
            self.requests.append(body)

    def snapshot(self) -> list[JsonObject]:
        with self.lock:
            return list(self.requests)


@dataclass
class RunningExternalA2A:
    server: ThreadingHTTPServer
    state: ExternalA2AState
    thread: threading.Thread

    @property
    def port(self) -> int:
        return int(self.server.server_address[1])

    @property
    def card_url(self) -> str:
        return f"http://host.docker.internal:{self.port}/.well-known/agent-card.json"

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5.0)


def _card(state: ExternalA2AState) -> JsonObject:
    return {
        "name": "External A2A agent",
        "description": "Fake external A2A agent registered in Nacos by Agent Card URL.",
        "version": "1.0.0",
        "supportedInterfaces": [
            {
                "url": state.base_url,
                "protocolBinding": "JSONRPC",
                "protocolVersion": "1.0",
            }
        ],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["application/json"],
        "skills": [
            {
                "id": "external",
                "name": "External answers",
                "description": "Answer delegated tasks from the external A2A agent.",
                "tags": ["external", "a2a"],
                "examples": ["Answer a delegated task."],
            }
        ],
    }


def _message_text(message: Mapping[str, object]) -> str:
    parts = message.get("parts")
    if not isinstance(parts, list):
        return ""
    texts: list[str] = []
    for item in cast(list[object], parts):
        if isinstance(item, Mapping):
            text = cast(Mapping[str, object], item).get("text")
            if isinstance(text, str):
                texts.append(text)
    return " ".join(texts)


def _task_for(message: Mapping[str, object]) -> JsonObject:
    message_id = str(message.get("messageId", ""))
    metadata = message.get("metadata")
    metadata_map: Mapping[str, object] = (
        cast(Mapping[str, object], metadata) if isinstance(metadata, Mapping) else {}
    )
    text = _message_text(message)
    output: JsonObject = {
        "answer": f"EXTERNAL_ANSWER: {text}",
        "confidence": 0.8,
    }
    return {
        "id": f"external-task-{message_id}",
        "contextId": f"external-context-{message_id}",
        "status": {"state": "TASK_STATE_COMPLETED"},
        "metadata": {
            "runStatus": "completed",
            "agentId": "external",
            "idempotencyKey": metadata_map.get("idempotency_key", ""),
            "parentRunId": metadata_map.get("parent_run_id", ""),
        },
        "artifacts": [
            {
                "artifactId": "output",
                "name": "output",
                "description": "Validated external output",
                "parts": [{"data": output, "mediaType": "application/json"}],
            }
        ],
    }


def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: JsonObject) -> None:
    data = json.dumps(payload).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(data)))
    handler.end_headers()
    handler.wfile.write(data)


def make_handler(state: ExternalA2AState) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            if self.path == "/.well-known/agent-card.json":
                with state.lock:
                    state.card_requests += 1
                _send_json(self, 200, _card(state))
                return
            _send_json(self, 404, {"error": f"unknown path {self.path}"})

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
            if self.path != "/a2a":
                _send_json(self, 404, {"error": f"unknown path {self.path}"})
                return
            method = body.get("method")
            request_id = body.get("id", 1)
            params = body.get("params")
            if method != "SendMessage" or not isinstance(params, dict):
                _send_json(
                    self,
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32601, "message": f"unsupported method {method}"},
                    },
                )
                return
            message = cast(JsonObject, params).get("message")
            if not isinstance(message, dict):
                _send_json(
                    self,
                    200,
                    {
                        "jsonrpc": "2.0",
                        "id": request_id,
                        "error": {"code": -32602, "message": "message is required"},
                    },
                )
                return
            state.record(cast(JsonObject, message))
            task = _task_for(cast(Mapping[str, object], message))
            _send_json(
                self,
                200,
                {"jsonrpc": "2.0", "id": request_id, "result": {"task": task}},
            )

    return Handler


def start_external_a2a_stub(
    host: str = "0.0.0.0", port: int = 18090, *, advertised_url: str | None = None
) -> RunningExternalA2A:
    """Start the fake external A2A HTTP server in a background daemon thread."""
    state = ExternalA2AState()
    server = ThreadingHTTPServer((host, port), make_handler(state))
    selected_port = int(server.server_address[1])
    state.base_url = (
        advertised_url
        if advertised_url is not None
        else f"http://host.docker.internal:{selected_port}/a2a"
    )
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    thread.start()
    return RunningExternalA2A(server=server, state=state, thread=thread)


def main() -> None:
    """Run the fake external A2A agent in the foreground for manual checks."""
    parser = argparse.ArgumentParser(description="Fake external A2A 1.0 HTTP agent")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=18090)
    args = parser.parse_args()
    stub = start_external_a2a_stub(host=str(args.host), port=int(args.port))
    print(f"External A2A stub listening on http://{args.host}:{stub.port}", flush=True)
    try:
        stub.thread.join()
    except KeyboardInterrupt:
        stub.stop()


if __name__ == "__main__":
    main()
