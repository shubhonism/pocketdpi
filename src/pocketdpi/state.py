"""Everything that changes while pocketdpi runs, held in memory.

All handlers run on one event loop and never await between reading and writing
this state, so there are no locks. Restarting, or POST /_pocket/reset, gives a
clean country back.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import math
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import httpx

from .world import World, build_world

MAX_LOGGED_BODY = 20_000
_AMOUNT = re.compile(r"^[0-9]{1,13}(\.[0-9]{1,2})?\Z")


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime | None = None) -> str:
    """ISO 8601 with milliseconds and Z, the form all four specifications accept."""
    text = (moment or now()).astimezone(timezone.utc).isoformat(timespec="milliseconds")
    return text.replace("+00:00", "Z")


def _refuse_constant(name: str) -> None:
    raise ValueError(f"{name} is not JSON")


def _finite(text: str) -> float:
    number = float(text)
    if not math.isfinite(number):
        raise ValueError(f"{text} is too large")
    return number


def read_strict_json(text: str | bytes) -> Any:
    """Like json.loads, without its extras: NaN, Infinity and 1e999 are refused.

    Python accepts them, but can't send them on as valid JSON later.
    """
    return json.loads(text, parse_constant=_refuse_constant, parse_float=_finite)


def parse_time(text: Any) -> datetime | None:
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def parse_amount(text: Any) -> Decimal | None:
    """A positive amount with at most two decimals, or None."""
    if not isinstance(text, str) or not _AMOUNT.match(text):
        return None
    return Decimal(text) or None


@dataclass
class Settings:
    seed: int = 1
    people: int = 200
    currency: str = "USD"
    base_url: str = "http://127.0.0.1:8374"
    signing_alg: str = "PS256"
    strict: bool = False  # require bearer tokens on the registry, mapper and payment APIs


@dataclass
class Payment:
    """One credit to one person's account, whichever API asked for it."""

    reference: str
    payer: str
    payee_fa: str
    amount: Decimal
    currency: str
    channel: str  # "g2p" or "fspiop"
    status: str  # "pending", "done"
    at: str

    def public(self) -> dict[str, Any]:
        return {**self.__dict__, "amount": str(self.amount)}


@dataclass
class Fault:
    """Make requests whose path starts with a prefix slow or broken."""

    path: str
    status: int | None
    delay_ms: int
    times: int


class State:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._first = (settings.seed, settings.people)
        self._event_ids = itertools.count(1)
        self._tasks: set[asyncio.Task] = set()
        self._resets: list[Callable[[], None]] = []
        self._http: httpx.AsyncClient | None = None
        self.reset()

    def reset(self, seed: int | None = None, people: int | None = None) -> None:
        """Start over, with the country the server was started with unless told otherwise."""
        self.settings.seed = self._first[0] if seed is None else seed
        self.settings.people = self._first[1] if people is None else people
        for task in self._tasks:
            task.cancel()
        self.world: World = build_world(self.settings.seed, self.settings.people)
        self.payments: list[Payment] = []
        self.events: deque[dict[str, Any]] = deque(maxlen=1000)
        self.inbox: deque[dict[str, Any]] = deque(maxlen=1000)
        self.faults: list[Fault] = []
        for reset in self._resets:
            reset()

    def on_reset(self, callback: Callable[[], None]) -> None:
        """Let a service clear its own state together with the world."""
        self._resets.append(callback)
        callback()

    # -- events -----------------------------------------------------------------

    def log(self, kind: str, **details: Any) -> dict[str, Any]:
        event = {"id": next(self._event_ids), "at": iso(), "kind": kind, **details}
        self.events.append(event)
        return event

    # -- background work --------------------------------------------------------

    def later(self, seconds: float, action: Callable[[], Any]) -> None:
        """Run an action, plain or async, after a delay. A reset cancels it."""

        async def run() -> None:
            await asyncio.sleep(seconds)
            result = action()
            if asyncio.iscoroutine(result):
                await result

        task = asyncio.get_running_loop().create_task(run())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def deliver(
        self, method: str, url: str, body: Any, headers: dict[str, str] | None = None
    ) -> None:
        """Send a callback in the background, the way the real systems do."""
        self.later(0, lambda: self._deliver(method, url, body, headers or {}))

    async def _deliver(self, method: str, url: str, body: Any, headers: dict[str, str]) -> None:
        event = self.log("callback", method=method, url=url, request=body, status=None)
        inbox_prefix = f"{self.settings.base_url}/_pocket/inbox"
        if url.startswith(inbox_prefix):
            self.receive(method, url[len(inbox_prefix) :], body)
            event["status"] = 200
            return
        if self._http is None:
            # Callbacks go to the developer's own machine, so proxies are ignored.
            self._http = httpx.AsyncClient(timeout=10, trust_env=False)
        try:
            content = None if body is None else json.dumps(body).encode()
            merged = {"content-type": "application/json", **headers}
            response = await self._http.request(method, url, content=content, headers=merged)
            event["status"] = response.status_code
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            event["error"] = f"{type(exc).__name__}: {exc}"

    def receive(self, method: str, path: str, body: Any) -> None:
        self.inbox.append({"at": iso(), "method": method, "path": path or "/", "body": body})

    async def close(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._http is not None:
            await self._http.aclose()

    # -- money ------------------------------------------------------------------

    def credit(
        self, reference: str, payer: str, payee_fa: str, amount: Decimal, channel: str
    ) -> Payment:
        """Credit an account now, or after the account's settling delay."""
        account = self.world.accounts[payee_fa]
        payment = Payment(
            reference, payer, payee_fa, amount, self.settings.currency, channel, "pending", iso()
        )
        self.payments.append(payment)

        def settle() -> None:
            account.balance += amount
            payment.status = "done"

        if account.settle_seconds:
            self.later(account.settle_seconds, settle)
        else:
            settle()
        return payment


@dataclass
class Money:
    """Why an account can't take a payment, in words both payment APIs reuse."""

    problem: str | None = None
    detail: str = field(default="")


def check_payee(state: State, fa: str, amount: Decimal) -> Money:
    account = state.world.accounts.get(fa)
    if account is None:
        return Money("unknown", f"No account {fa}")
    if account.status != "active":
        return Money("closed", f"Account {fa} is closed")
    if account.limit is not None and amount > account.limit:
        return Money("limit", f"Account {fa} accepts at most {account.limit} per payment")
    return Money()
