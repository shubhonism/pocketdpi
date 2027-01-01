"""G2P Connect: the ID-to-account mapper and government-to-person payments."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from typing import Any

from starlette.routing import Route

from .dci import TXN_STATUS, Action, async_endpoint, items, sync_endpoint
from .registry import find_transaction
from .state import Payment, State, check_payee, iso, now, parse_amount, parse_time
from .world import BANKS

_ADDRESS = re.compile(r"^[a-zA-Z0-9.:_-]+@[a-zA-Z0-9.-]+$")


def uin_from_id(text: Any) -> str:
    """Accept both "uin:9000000016@nid" and the bare number."""
    return str(text or "").partition("@")[0].rpartition(":")[2]


def _result(request: dict[str, Any], code: str | None = None, text: str = "") -> dict[str, Any]:
    result = {
        "reference_id": request["reference_id"],
        "timestamp": iso(),
        "status": "rjct" if code and code.startswith("rjct") else "succ",
    }
    if code:
        result["status_reason_code"] = code
    if text:
        result["status_reason_message"] = text
    return result


def _reply(message: dict[str, Any], verb: str, results: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "transaction_id": message["transaction_id"],
        "correlation_id": uuid.uuid4().hex,
        f"{verb}_response": results,
    }


class Mapper:
    def __init__(self, state: State):
        self.state = state

    def _resolve_one(self, request: dict[str, Any]) -> dict[str, Any]:
        world = self.state.world
        uin = uin_from_id(request.get("id"))
        if not uin and request.get("fa"):
            uin = next((u for u, fa in world.mapper.items() if fa == request["fa"]), "")
            if not uin:
                return _result(request, "succ.fa.not_found")
        if uin not in world.people:
            return _result(
                request, "rjct.id.invalid", "No such person" if uin else "Give an id or a fa"
            )
        if uin not in world.mapper:
            return _result(request, "succ.id.not_found", "This ID has no account linked to it")
        result = _result(request, "succ.id.active")
        if request.get("scope", "yes_no") == "details":
            fa = world.mapper[uin]
            bank = fa.partition("@")[2]
            result.update(
                fa=fa,
                id=f"uin:{uin}@nid",
                account_provider_info={"name": BANKS.get(bank, bank), "code": bank},
            )
        return result

    def resolve(self, message: dict[str, Any]) -> dict[str, Any]:
        requests = items(message, "resolve_request", ("reference_id", "timestamp"))
        return _reply(message, "resolve", [self._resolve_one(request) for request in requests])

    def _set(self, message: dict[str, Any], verb: str) -> dict[str, Any]:
        world, linking = self.state.world, verb == "link"
        # Only the link call has reason codes for a bad id or a bad address.
        bad_id = "rjct.id.invalid" if linking else "rjct.reference_id.invalid"
        bad_fa = "rjct.fa.invalid" if linking else "rjct.reference_id.invalid"
        results = []
        for request in items(message, f"{verb}_request", ("reference_id", "timestamp", "id", "fa")):
            uin, fa = uin_from_id(request["id"]), request["fa"]
            if uin not in world.people:
                results.append(_result(request, bad_id, "No such person"))
            elif fa not in world.accounts:
                results.append(_result(request, bad_fa, f"No account {fa}"))
            elif linking and uin in world.mapper:
                text = "Already linked. Use update to change the account."
                results.append(_result(request, bad_id, text))
            else:
                world.mapper[uin] = fa
                results.append({**_result(request), "fa": fa})
        return _reply(message, verb, results)

    def link(self, message: dict[str, Any]) -> dict[str, Any]:
        return self._set(message, "link")

    def update(self, message: dict[str, Any]) -> dict[str, Any]:
        return self._set(message, "update")

    def unlink(self, message: dict[str, Any]) -> dict[str, Any]:
        results = []
        for request in items(message, "unlink_request", ("reference_id", "timestamp", "id")):
            if self.state.world.mapper.pop(uin_from_id(request["id"]), None) is None:
                text = "This ID has no account linked to it"
                results.append(_result(request, "rjct.reference_id.invalid", text))
            else:
                results.append(_result(request))
        return _reply(message, "unlink", results)

    def routes(self) -> list[Route]:
        routes = []
        for verb in ("resolve", "link", "update", "unlink"):
            handler, key, action = getattr(self, verb), f"{verb}_response", Action.named(verb)
            sync = sync_endpoint(Action.named(verb, "link"), handler, key)
            later = async_endpoint(self.state, action, handler, key)
            routes.append(Route(f"/mapper/sync/{verb}", sync, methods=["POST"]))
            routes.append(Route(f"/mapper/{verb}", later, methods=["POST"]))
        return routes


class Disbursements:
    def __init__(self, state: State):
        self.state = state
        self._transactions: dict[str, dict[str, Any]] = {}
        self._references: set[str] = set()
        state.on_reset(self._clear)

    def _clear(self) -> None:
        self._transactions.clear()
        self._references.clear()

    def _problem(self, order: dict[str, Any]) -> tuple[str, str] | None:
        """The first reason not to pay this order, as a reason code and a message."""
        world, currency = self.state.world, self.state.settings.currency
        if order["reference_id"] in self._references:
            return "rjct.reference_id.duplicate", "This reference_id was already used"
        amount = parse_amount(order["amount"])
        if amount is None or "." not in order["amount"]:
            return "rjct.amount.invalid", 'amount must be text such as "50.00"'
        if order.get("currency_code", currency) != currency:
            return "rjct.currency_code.invalid", f"Only {currency} is supported"
        payer = world.accounts.get(order["payer_fa"])
        if payer is None or payer.owner_uin is not None:
            return "rjct.payer_fa.invalid", "payer_fa must be a programme account"
        if payer.balance < amount:
            return "rjct.payer_fa.invalid", "The programme account has too little money"
        if not _ADDRESS.match(str(order["payee_fa"])):
            return "rjct.payee_fa.invalid", "payee_fa must look like account:123@bank"
        money = check_payee(self.state, order["payee_fa"], amount)
        if money.problem:
            field = "amount" if money.problem == "limit" else "payee_fa"
            return f"rjct.{field}.invalid", money.detail
        due = order.get("scheduled_timestamp")
        if due and ((moment := parse_time(due)) is None or moment < now()):
            return "rjct.schedule_ts.invalid", "The scheduled time must be a time in the future"
        return None

    def _pay(self, order: dict[str, Any]) -> dict[str, Any]:
        """Check one order and move the money.

        The result is live: its status turns from pdng to succ when a slow or
        scheduled payment settles, so a later status call sees the change.
        """
        problem = self._problem(order)
        result = _result(order, *(problem or ()))
        result.update(payer_fa=order["payer_fa"], payee_fa=order["payee_fa"])
        if problem:
            return result
        amount = parse_amount(order["amount"])
        assert amount is not None
        result.update(
            status="pdng", amount=order["amount"], currency_code=self.state.settings.currency
        )
        self._references.add(order["reference_id"])
        self.state.world.accounts[order["payer_fa"]].balance -= amount

        def start() -> None:
            payment = self.state.credit(
                order["reference_id"], order["payer_fa"], order["payee_fa"], amount, "g2p"
            )
            self._watch(result, payment)

        due = parse_time(order.get("scheduled_timestamp"))
        if due:
            self.state.later((due - now()).total_seconds(), start)
        else:
            start()
        return result

    def _watch(self, result: dict[str, Any], payment: Payment) -> None:
        if payment.status == "done":
            result["status"], result["timestamp"] = "succ", iso()
        else:
            self.state.later(0.05, lambda: self._watch(result, payment))

    def disburse(self, message: dict[str, Any]) -> dict[str, Any]:
        orders = items(message, "disbursements", ("reference_id", "payer_fa", "payee_fa", "amount"))
        result = {
            "transaction_id": message["transaction_id"],
            "correlation_id": uuid.uuid4().hex,
            "disbursements_status": [self._pay(order) for order in orders],
        }
        self._transactions[message["transaction_id"]] = result
        return result

    def _finish(self, result: dict[str, Any], send: Callable[[dict[str, Any]], None]) -> None:
        """Send the callback once nothing in the batch is pending any more."""
        entries = result["disbursements_status"]
        if any(entry["status"] == "pdng" for entry in entries):
            self.state.later(0.05, lambda: self._finish(result, send))
            return
        accounts = self.state.world.accounts
        dropped = [
            entry["payee_fa"]
            for entry in entries
            if entry["status"] == "succ" and accounts[entry["payee_fa"]].drop_callback
        ]
        if dropped:
            self.state.log("dropped", reason="Test person: the callback is lost", accounts=dropped)
        else:
            send(result)

    def status(self, message: dict[str, Any]) -> dict[str, Any]:
        result = find_transaction(message, self._transactions, "disbursements_status")
        return {
            "transaction_id": message["transaction_id"],
            "correlation_id": uuid.uuid4().hex,
            "txnstatus_response": {"txn_type": "on-disburse", "txn_status": result},
        }

    def routes(self) -> list[Route]:
        key = "disbursements_status"
        sync = sync_endpoint(Action.named("disburse", "search"), self.disburse, key)
        later = async_endpoint(
            self.state, Action.named("disburse"), self.disburse, key, self._finish
        )
        status = sync_endpoint(TXN_STATUS, self.status)
        status_later = async_endpoint(self.state, TXN_STATUS, self.status)
        return [
            Route("/disburse/sync/disburse", sync, methods=["POST"]),
            Route("/disburse", later, methods=["POST"]),
            Route("/disburse/sync/txn/status", status, methods=["POST"]),
            Route("/disburse/txn/status", status_later, methods=["POST"]),
        ]
