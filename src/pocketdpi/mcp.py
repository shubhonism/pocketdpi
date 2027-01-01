"""An MCP server over stdio, so any MCP client can use the public services.

MCP over stdio is JSON-RPC with one message per line. Tools are all pocketdpi
offers, which is little enough to speak directly, with no extra dependency.
"""

from __future__ import annotations

import json
import sys
from typing import IO, Any

from . import __version__
from .client import Pocket
from .tools import TOOLS, Toolbox, ToolError

PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
INSTRUCTIONS = (
    "These tools reach a test copy of a country's registries and payment system. "
    "Every person in it is made up."
)


class McpServer:
    def __init__(self, pocket: Pocket):
        self.toolbox = Toolbox(pocket)

    def handle(self, message: Any) -> dict[str, Any] | None:
        """Answer one JSON-RPC message. Notifications get no answer."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, -32600, "Not a JSON-RPC 2.0 message")
        method, request_id = message.get("method"), message.get("id")
        if "id" not in message or method is None:
            return None
        params = message.get("params") or {}
        if method == "initialize":
            asked = params.get("protocolVersion")
            version = asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
            return _result(
                request_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "pocketdpi", "version": __version__},
                    "instructions": INSTRUCTIONS,
                },
            )
        if method == "ping":
            return _result(request_id, {})
        if method == "tools/list":
            return _result(request_id, {"tools": TOOLS})
        if method == "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or name not in {tool["name"] for tool in TOOLS}:
                return _error(request_id, -32602, f"Unknown tool: {name}")
            try:
                text, failed = json.dumps(self.toolbox.call(name, arguments)), False
            except ToolError as error:
                text, failed = str(error), True
            content = [{"type": "text", "text": text}]
            return _result(request_id, {"content": content, "isError": failed})
        return _error(request_id, -32601, f"Unknown method: {method}")


def _result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def run(pocket: Pocket, source: IO[str] = sys.stdin, sink: IO[str] = sys.stdout) -> None:
    server = McpServer(pocket)
    for line in source:
        if not line.strip():
            continue
        try:
            answer = server.handle(json.loads(line))
        except ValueError:
            answer = _error(None, -32700, "Not valid JSON")
        if answer is not None:
            sink.write(json.dumps(answer) + "\n")
            sink.flush()
