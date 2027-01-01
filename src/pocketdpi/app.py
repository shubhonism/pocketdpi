"""Puts the services together into one web application."""

from __future__ import annotations

import asyncio
import contextlib
import secrets
import time
from collections.abc import AsyncIterator
from datetime import date
from importlib import resources
from typing import Any
from urllib.parse import parse_qs

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from . import __version__
from .g2p import Disbursements, Mapper
from .identity import DEMO_CLIENT, Identity
from .registry import Registry
from .state import MAX_LOGGED_BODY, Fault, Settings, State, read_strict_json
from .switch import Switch, SwitchError
from .world import DISTRICTS, Person

_PROTECTED = ("/social/", "/civil/", "/mapper/", "/disburse")
MAX_PEOPLE = 100_000
MACHINE_CLIENT = ("demo-system", "demo-secret")


def _readable(body: bytes) -> Any:
    if not body:
        return None
    text = body[:MAX_LOGGED_BODY].decode(errors="replace")
    try:
        return read_strict_json(text)
    except ValueError:
        return text


class Recorder:
    """Logs each call for the inspector, and applies faults and strict mode."""

    def __init__(self, app: ASGIApp, state: State, tokens: dict[str, float]):
        self.app, self.state, self.tokens = app, state, tokens

    def _take_fault(self, path: str) -> Fault | None:
        for fault in self.state.faults:
            if path.startswith(fault.path):
                fault.times -= 1
                if fault.times <= 0:
                    self.state.faults.remove(fault)
                return fault
        return None

    def _allowed(self, scope: Scope) -> bool:
        if not self.state.settings.strict or not scope["path"].startswith(_PROTECTED):
            return True
        value = dict(scope["headers"]).get(b"authorization", b"").decode(errors="replace")
        scheme, _, token = value.partition(" ")
        return scheme.lower() == "bearer" and self.tokens.get(token.strip(), 0) > time.time()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"].startswith("/_pocket") or scope["path"] == "/":
            await self.app(scope, receive, send)
            return
        request_body, response_body = bytearray(), bytearray()
        event = self.state.log("request", method=scope["method"], url=scope["path"], status=None)
        if scope["query_string"]:
            event["url"] += "?" + scope["query_string"].decode(errors="replace")

        async def listen() -> Message:
            message = await receive()
            if len(request_body) < MAX_LOGGED_BODY:
                request_body.extend(message.get("body", b""))
            return message

        async def speak(message: Message) -> None:
            if message["type"] == "http.response.start":
                event["status"] = message["status"]
            elif len(response_body) < MAX_LOGGED_BODY:
                response_body.extend(message.get("body", b""))
            await send(message)

        fault = self._take_fault(scope["path"])
        if fault and fault.delay_ms:
            await asyncio.sleep(fault.delay_ms / 1000)
        app = self.app
        if fault and fault.status:
            text = "Fault set through /_pocket/faults"
            error = {"errors": [{"code": "err.service.unavailable", "message": text}]}
            app = JSONResponse(error, fault.status)
        elif not self._allowed(scope):
            text = "Get a token from /oauth2/client/token first"
            error = {"errors": [{"code": "err.request.unauthorized", "message": text}]}
            app = JSONResponse(error, 401)
        try:
            await app(scope, listen, speak)
        finally:
            event["request"] = _readable(bytes(request_body))
            event["response"] = _readable(bytes(response_body))


def describe_person(state: State, person: Person) -> dict[str, Any]:
    fa = state.world.mapper.get(person.uin)
    account = state.world.accounts.get(fa or "")
    return {
        "uin": person.uin,
        "name": person.name,
        "sex": person.sex,
        "birth_date": person.birth_date.isoformat(),
        "district": DISTRICTS[person.district],
        "phone": person.phone,
        "household_id": person.household_id,
        "account": fa,
        "balance": str(account.balance) if account else None,
        "test_case": person.test_case,
    }


def create_app(settings: Settings | None = None) -> Starlette:
    settings = settings or Settings()
    state = State(settings)
    identity = Identity(state)
    switch = Switch(state)
    tokens: dict[str, float] = {}
    state.on_reset(tokens.clear)

    async def home(request: Request) -> Response:
        page = resources.files("pocketdpi").joinpath("inspector.html").read_text("utf-8")
        return HTMLResponse(page)

    async def info(request: Request) -> Response:
        return JSONResponse(
            {
                "name": "pocketdpi",
                "version": __version__,
                "settings": {k: v for k, v in settings.__dict__.items()},
                "people": len(state.world.people),
                "payments": len(state.payments),
            }
        )

    async def people(request: Request) -> Response:
        listed = list(state.world.people.values())
        if request.query_params.get("all") is None:
            listed = state.world.test_people()
        return JSONResponse([describe_person(state, person) for person in listed])

    async def change_person(request: Request) -> Response:
        """Edit a person, to set up a case that the test people don't cover."""
        person = state.world.people.get(request.path_params["uin"])
        if person is None:
            return JSONResponse({"error": "No such person"}, 404)
        try:
            body = read_strict_json(await request.body())
            if "note" in body:
                person.note = str(body["note"])
            if "death_date" in body:
                died = body["death_date"]
                person.death_date = date.fromisoformat(died) if died else None
        except (ValueError, TypeError) as error:
            return JSONResponse({"error": str(error)}, 400)
        return JSONResponse(describe_person(state, person))

    async def payments(request: Request) -> Response:
        return JSONResponse([payment.public() for payment in state.payments])

    async def events(request: Request) -> Response:
        try:
            after = int(request.query_params.get("after") or 0)
        except ValueError:
            return JSONResponse({"error": "after must be a whole number"}, 400)
        return JSONResponse([event for event in state.events if event["id"] > after])

    async def inbox(request: Request) -> Response:
        """A place for callbacks to land when you have no server of your own."""
        if request.method == "GET":
            return JSONResponse(list(state.inbox))
        if request.method == "DELETE":
            state.inbox.clear()
            return Response(status_code=204)
        path = "/" + request.path_params.get("path", "")
        state.receive(request.method, path, _readable(await request.body()))
        return Response(status_code=200)

    async def faults(request: Request) -> Response:
        if request.method == "DELETE":
            state.faults.clear()
            return Response(status_code=204)
        if request.method == "POST":
            try:
                body = read_strict_json(await request.body())
                status = body.get("status")
                fault = Fault(
                    path=str(body["path"]),
                    status=int(status) if status is not None else None,
                    delay_ms=int(body.get("delay_ms", 0)),
                    times=int(body.get("times", 1)),
                )
                if fault.status is not None and not 400 <= fault.status <= 599:
                    raise ValueError("status must be 400 to 599")
                if not 0 <= fault.delay_ms <= 60_000:
                    raise ValueError("delay_ms must be 0 to 60000")
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
                return JSONResponse({"error": f"{type(error).__name__}: {error}"}, 400)
            state.faults.append(fault)
        return JSONResponse([fault.__dict__ for fault in state.faults])

    async def participants(request: Request) -> Response:
        if request.method == "POST":
            try:
                body = read_strict_json(await request.body())
                return JSONResponse(switch.register(body), 201)
            except SwitchError as error:
                return JSONResponse(error.body(), error.status)
            except (ValueError, AttributeError):
                return JSONResponse({"error": "The body must be a JSON object"}, 400)
        return JSONResponse([p.public() for p in switch.books.participants.values()])

    async def reset(request: Request) -> Response:
        try:
            body = read_strict_json(await request.body() or b"{}")
            numbers = {key: int(body[key]) for key in ("seed", "people") if key in body}
            if not 11 <= numbers.get("people", 11) <= MAX_PEOPLE:
                raise ValueError
        except (ValueError, TypeError, OverflowError):
            text = f"seed must be a whole number, and people one from 11 to {MAX_PEOPLE}"
            return JSONResponse({"error": text}, 400)
        state.reset(**numbers)
        return await info(request)

    async def demo_client(request: Request) -> Response:
        return JSONResponse(
            {"client_id": DEMO_CLIENT, "private_key": identity.demo_key.private_jwk()}
        )

    async def machine_token(request: Request) -> Response:
        """The token call from the SPDCI authorization API."""
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        if form.get("grant_type") != "client_credentials":
            return JSONResponse({"error": "unsupported_grant_type"}, 400)
        if (form.get("client_id"), form.get("client_secret")) != MACHINE_CLIENT:
            return JSONResponse({"error": "invalid_client"}, 401)
        token = secrets.token_urlsafe(24)
        tokens[token] = time.time() + 3600
        return JSONResponse({"access_token": token, "token_type": "bearer", "expires_in": 3600})

    @contextlib.asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        yield
        await state.close()

    routes = [
        Route("/", home),
        Route("/_pocket/info", info),
        Route("/_pocket/people", people),
        Route("/_pocket/people/{uin}", change_person, methods=["PATCH"]),
        Route("/_pocket/payments", payments),
        Route("/_pocket/events", events),
        Route("/_pocket/inbox", inbox, methods=["GET", "POST", "PUT", "PATCH", "DELETE"]),
        Route("/_pocket/inbox/{path:path}", inbox, methods=["POST", "PUT", "PATCH"]),
        Route("/_pocket/faults", faults, methods=["GET", "POST", "DELETE"]),
        Route("/_pocket/participants", participants, methods=["GET", "POST"]),
        Route("/_pocket/reset", reset, methods=["POST"]),
        Route("/_pocket/demo-client", demo_client),
        Route("/oauth2/client/token", machine_token, methods=["POST"]),
        *identity.routes(),
        *Registry(state, "social").routes(),
        *Registry(state, "civil").routes(),
        *Mapper(state).routes(),
        *Disbursements(state).routes(),
        *switch.routes(),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.pocket = state
    app.add_middleware(Recorder, state=state, tokens=tokens)
    return app
