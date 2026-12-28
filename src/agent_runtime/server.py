"""Container entrypoint: serve the HTTP API on :8000 and internal A2A on A2A_PORT (:8001)."""

import asyncio
import contextlib
import signal
from collections.abc import Generator

import uvicorn

from agent_runtime.composition import build_runtime
from agent_runtime.infrastructure.config import Settings, load_settings
from agent_runtime.infrastructure.logging import configure_json_logging

API_PORT = 8000


class _SignalledServer(uvicorn.Server):
    """Uvicorn server without its own signal handlers (the runner owns shutdown)."""

    @contextlib.contextmanager
    def capture_signals(self) -> Generator[None, None, None]:
        yield


async def _serve(settings: Settings) -> None:
    runtime = build_runtime(settings)
    api_server = _SignalledServer(
        uvicorn.Config(runtime.build_api_app(), host="0.0.0.0", port=API_PORT, log_config=None)
    )
    a2a_server = _SignalledServer(
        uvicorn.Config(
            runtime.build_a2a_app(), host="0.0.0.0", port=settings.a2a_port, log_config=None
        )
    )
    tasks = [
        asyncio.create_task(api_server.serve(), name="api-server"),
        asyncio.create_task(a2a_server.serve(), name="a2a-server"),
    ]

    def request_stop() -> None:
        api_server.should_exit = True
        a2a_server.should_exit = True

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError):
            loop.add_signal_handler(sig, request_stop)

    await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    request_stop()
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result


def main() -> None:
    """Load settings and serve both ASGI applications until shutdown."""
    configure_json_logging()
    asyncio.run(_serve(load_settings()))


if __name__ == "__main__":
    main()
