"""Run pocketdpi, either in the foreground or on a thread of your program."""

from __future__ import annotations

import contextlib
import socket
import threading
import time
from collections.abc import Iterator

import uvicorn

from .app import create_app
from .client import Pocket
from .state import Settings


def _free_port(host: str) -> int:
    with socket.socket() as probe:
        probe.bind((host, 0))
        return probe.getsockname()[1]


def _config(settings: Settings, host: str, port: int, log_level: str) -> uvicorn.Config:
    return uvicorn.Config(
        create_app(settings),
        host=host,
        port=port,
        log_level=log_level,
        ws="none",
        timeout_keep_alive=75,
    )


def serve(settings: Settings, host: str, port: int) -> None:
    uvicorn.Server(_config(settings, host, port, "warning")).run()


@contextlib.contextmanager
def running(
    settings: Settings | None = None, host: str = "127.0.0.1", port: int = 0
) -> Iterator[Pocket]:
    """Start a server on a thread, hand back a client for it, and stop it afterwards.

    with pocketdpi.server.running() as pocket:
        print(pocket.url)
    """
    settings = settings or Settings()
    port = port or _free_port(host)
    settings.base_url = f"http://{host}:{port}"
    server = uvicorn.Server(_config(settings, host, port, "error"))
    thread = threading.Thread(target=server.run, name="pocketdpi", daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        if not thread.is_alive() or time.monotonic() > deadline:
            raise RuntimeError(f"pocketdpi did not start on {settings.base_url}")
        time.sleep(0.01)
    try:
        with Pocket(settings.base_url) as pocket:
            yield pocket
    finally:
        server.should_exit = True
        thread.join(timeout=10)
