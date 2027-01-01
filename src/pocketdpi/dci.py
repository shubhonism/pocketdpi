"""The message envelope shared by the SPDCI registries and the G2P Connect APIs.

Both families wrap every request and callback in the same three parts
(signature, header, message), answer asynchronous calls with an ACK, and send
the result later to the caller's sender_uri.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from .state import State, iso, parse_time, read_strict_json

Handler = Callable[[dict[str, Any]], dict[str, Any]]


class BadRequest(Exception):
    """The request can't be read at all. Becomes an HTTP error or an ERR ack."""

    def __init__(self, message: str, code: str = "err.request.bad", status: int = 400):
        super().__init__(message)
        self.code, self.status = code, status


def http_error(error: BadRequest) -> JSONResponse:
    body = {"errors": [{"code": error.code, "message": str(error)}]}
    return JSONResponse(body, error.status)


async def read_json(request: Request) -> dict[str, Any]:
    try:
        body = read_strict_json(await request.body())
    except ValueError:
        raise BadRequest("The body is not valid JSON") from None
    if not isinstance(body, dict):
        raise BadRequest("The body must be a JSON object")
    return body


@dataclass(frozen=True)
class Action:
    """One verb of the API, and the names that go with it.

    The published G2P Connect files list the wrong action names for some of the
    synchronous endpoints ("link" for resolve, for example). A client generated
    from those files would send them, so they are accepted as aliases.
    """

    name: str
    reply: str
    callback_path: str
    aliases: tuple[str, ...] = ()

    @classmethod
    def named(cls, name: str, *aliases: str) -> Action:
        return cls(name, f"on-{name}", f"/on-{name}", aliases)


TXN_STATUS = Action("txn-status", "txn-on-status", "/txn/on-status")


def _header_problem(header: dict[str, Any], action: Action) -> tuple[str, str] | None:
    """The first broken header rule, as a reason code and a message."""
    if header.get("version", "1.0.0") != "1.0.0":
        return "rjct.version.invalid", "Only version 1.0.0 is supported"
    if parse_time(header.get("message_ts")) is None:
        return "rjct.message_ts.invalid", "message_ts must be an ISO 8601 date and time"
    if header.get("action") not in (action.name, *action.aliases):
        return "rjct.action.invalid", f"action must be {action.name!r} on this endpoint"
    total = header.get("total_count")
    if not isinstance(total, int) or isinstance(total, bool) or total < 0:
        return "rjct.total_count.invalid", "total_count must be a whole number"
    return None


def _unpack(body: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    header, message = body.get("header"), body.get("message")
    if not isinstance(header, dict) or not isinstance(message, dict):
        raise BadRequest("The body needs a header object and a message object")
    missing = [name for name in ("message_id", "sender_id") if not header.get(name)]
    if missing:
        raise BadRequest(f"The header is missing {', '.join(missing)}")
    if not all(isinstance(header.get(name, ""), str) for name in ("sender_id", "receiver_id")):
        raise BadRequest("sender_id and receiver_id must be text")
    if "ciphertext" in message:
        raise BadRequest("Encrypted messages are not supported", "err.encryption.invalid")
    transaction_id = message.get("transaction_id")
    if not isinstance(transaction_id, str) or not 0 < len(transaction_id) <= 99:
        raise BadRequest("message.transaction_id must be text of 1 to 99 characters")
    return header, message


def _reply_envelope(
    request_header: dict[str, Any],
    action: Action,
    message: dict[str, Any] | None,
    problem: tuple[str, str] | None = None,
    count: int | None = None,
) -> dict[str, Any]:
    header: dict[str, Any] = {
        "version": "1.0.0",
        "message_id": str(uuid.uuid4()),
        "message_ts": iso(),
        "action": action.reply,
        "status": "rjct" if problem else "succ",
        "sender_id": request_header.get("receiver_id") or "pocketdpi",
        "receiver_id": request_header["sender_id"],
        "is_msg_encrypted": False,
    }
    if problem:
        header["status_reason_code"], header["status_reason_message"] = problem
    if count is not None:
        header["total_count"] = header["completed_count"] = count
    return {"header": header, **({"message": message} if message is not None else {})}


def callback_url(sender_uri: str, action: Action) -> str:
    """Where a callback goes.

    The specifications show sender_uri both as a base address and as the full
    callback address, so both work: the last path part is added only when it is
    not there yet.
    """
    base = sender_uri.rstrip("/")
    path = action.callback_path
    return base if base.endswith(path) else base + path


def sync_endpoint(action: Action, handler: Handler, count_key: str | None = None) -> Callable:
    """An endpoint that answers in the same HTTP response."""

    async def endpoint(request: Request) -> Response:
        try:
            header, message = _unpack(await read_json(request))
            problem = _header_problem(header, action)
            if problem:
                return JSONResponse(_reply_envelope(header, action, None, problem))
            result = handler(message)
        except BadRequest as error:
            return http_error(error)
        count = len(result.get(count_key, [])) if count_key else None
        return JSONResponse(_reply_envelope(header, action, result, count=count))

    return endpoint


def async_endpoint(
    state: State,
    action: Action,
    handler: Handler,
    count_key: str | None = None,
    finish: Callable[[dict[str, Any], Callable[[dict[str, Any]], None]], None] | None = None,
) -> Callable:
    """An endpoint that says ACK now and sends the result to sender_uri later.

    finish(result, send) lets a service hold the callback back until its work
    is settled. Without it the callback goes out at once.
    """

    def ack(status: str, error: BadRequest | None = None, correlation_id: str = "") -> Response:
        message: dict[str, Any] = {
            "ack_status": status,
            "timestamp": iso(),
            "correlation_id": correlation_id or uuid.uuid4().hex,
        }
        if error:
            message["error"] = {"code": error.code, "message": str(error)}
        return JSONResponse({"message": message})

    async def endpoint(request: Request) -> Response:
        try:
            body = await read_json(request)
        except BadRequest as error:
            return http_error(error)
        try:
            header, message = _unpack(body)
            problem = _header_problem(header, action)
            if problem:
                raise BadRequest(f"{problem[0]}: {problem[1]}")
            sender_uri = header.get("sender_uri")
            if not isinstance(sender_uri, str) or not sender_uri.startswith(
                ("http://", "https://")
            ):
                raise BadRequest(
                    "The header needs an http(s) sender_uri to send the result to",
                    "err.sender_uri.invalid",
                )
            result = handler(message)
        except BadRequest as error:
            return ack("ERR", error)

        def send(final: dict[str, Any]) -> None:
            count = len(final.get(count_key, [])) if count_key else None
            envelope = _reply_envelope(header, action, final, count=count)
            state.deliver("POST", callback_url(sender_uri, action), envelope)

        if finish:
            finish(result, send)
        else:
            send(result)
        return ack("ACK", correlation_id=result.get("correlation_id", ""))

    return endpoint


def items(message: dict[str, Any], key: str, required: tuple[str, ...]) -> list[dict[str, Any]]:
    """The list of work in a message, with the fields every entry must have."""
    entries = message.get(key)
    if not isinstance(entries, list) or not entries:
        raise BadRequest(f"message.{key} must be a list with at least one entry")
    for position, entry in enumerate(entries):
        if not isinstance(entry, dict):
            raise BadRequest(f"message.{key}[{position}] must be an object")
        missing = [name for name in required if entry.get(name) in (None, "")]
        if missing:
            raise BadRequest(f"message.{key}[{position}] is missing {', '.join(missing)}")
        for name in ("reference_id", "id", "fa", "payer_fa", "payee_fa"):
            if not isinstance(entry.get(name, ""), str):
                raise BadRequest(f"message.{key}[{position}].{name} must be text")
    return entries
