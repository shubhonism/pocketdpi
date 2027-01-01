from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Iterator

import pytest


class Listener:
    """A tiny HTTP server that remembers what it is sent, like a real bank would run."""

    def __init__(self) -> None:
        self.received: list[dict] = []
        self.arrived = threading.Condition()
        listener = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def _take(self) -> None:
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                with listener.arrived:
                    listener.received.append(
                        {
                            "method": self.command,
                            "path": self.path,
                            "headers": {k.lower(): v for k, v in self.headers.items()},
                            "body": json.loads(body) if body else None,
                        }
                    )
                    listener.arrived.notify_all()
                self.send_response(200)
                self.send_header("content-length", "0")
                self.end_headers()

            do_GET = do_POST = do_PUT = do_PATCH = _take

            def log_message(self, *_: object) -> None:
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def wait(self, method: str, path_part: str, timeout: float = 5) -> dict:
        def found() -> dict | None:
            return next(
                (
                    call
                    for call in self.received
                    if call["method"] == method and path_part in call["path"]
                ),
                None,
            )

        with self.arrived:
            assert self.arrived.wait_for(found, timeout), (
                f"no {method} {path_part}, got {[(c['method'], c['path']) for c in self.received]}"
            )
            return found()  # type: ignore[return-value]


@pytest.fixture
def listener() -> Iterator[Listener]:
    listener = Listener()
    yield listener
    listener.server.shutdown()
    listener.server.server_close()
