"""A payment switch that speaks the Mojaloop FSPIOP API, version 1.1.

Every call is answered with 202 and an empty body, and the real answer arrives
as a PUT to the caller's callback address. Register your own bank or wallet
with POST /_pocket/participants. The other banks are played by pocketdpi.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from email.utils import formatdate
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from .jose import JoseError, b64u, b64u_decode
from .state import State, check_payee, iso, now, parse_time, read_strict_json
from .world import Person

_MEDIA = re.compile(r"^application/vnd\.interoperability\.([a-zA-Z]+)\+json(?:;version=([\d.]+))?$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
_AMOUNT = re.compile(r"^([0]|([1-9][0-9]{0,17}))([.][0-9]{0,3}[1-9])?$")
_SECRET = b"pocketdpi payee bank secret, for tests only"
_ID_TYPES = ("MSISDN", "EMAIL", "PERSONAL_ID", "ACCOUNT_ID")


class SwitchError(Exception):
    def __init__(self, code: str, description: str, status: int = 400):
        super().__init__(description)
        self.code, self.status = code, status

    def body(self) -> dict[str, Any]:
        text = str(self)[:128]
        return {"errorInformation": {"errorCode": self.code, "errorDescription": text}}


def plain(amount: Decimal) -> str:
    """FSPIOP amounts may not end in a zero after the decimal point."""
    text = f"{amount:f}"
    return text.rstrip("0").rstrip(".") if "." in text else text


def _octets(data: bytes) -> bytes:
    """An ASN.1 OER variable-length octet string."""
    size = len(data)
    if size < 128:
        return bytes([size]) + data
    length = size.to_bytes((size.bit_length() + 7) // 8, "big")
    return bytes([128 + len(length)]) + length + data


def ilp_packet(amount: Decimal, address: str, transaction: dict[str, Any]) -> str:
    """The Interledger payment packet from section 4.5 of the API definition."""
    data = json.dumps(transaction, separators=(",", ":")).encode()
    minor_units = int(amount * 100).to_bytes(8, "big")
    return b64u(b"\x01" + minor_units + _octets(address.encode()) + _octets(data) + b"\x00")


def fulfilment_for(packet: str) -> bytes:
    return hmac.new(_SECRET, packet.encode(), hashlib.sha256).digest()


def condition_for(fulfilment: bytes) -> str:
    return b64u(hashlib.sha256(fulfilment).digest())


@dataclass
class Participant:
    fsp_id: str
    callback_url: str | None  # None means pocketdpi plays this bank
    liquidity: Decimal = Decimal("1000000")
    position: Decimal = Decimal("0")  # what it owes the others, minus what they owe it

    def public(self) -> dict[str, Any]:
        return {
            "fspId": self.fsp_id,
            "callbackUrl": self.callback_url,
            "liquidity": plain(self.liquidity),
            "position": plain(self.position),
            "simulated": self.callback_url is None,
        }


@dataclass
class Transfer:
    body: dict[str, Any]
    payer: str
    payee: str
    amount: Decimal
    state: str = "RESERVED"
    fulfilment: str | None = None
    error: SwitchError | None = None
    completed_at: datetime | None = None

    def public(self) -> dict[str, Any]:
        result: dict[str, Any] = {"transferState": self.state}
        if self.completed_at:
            result["completedTimestamp"] = iso(self.completed_at)
        if self.fulfilment:
            result["fulfilment"] = self.fulfilment
        return result


@dataclass
class _Books:
    participants: dict[str, Participant] = field(default_factory=dict)
    parties: dict[tuple[str, str], str] = field(default_factory=dict)  # registered by users
    quotes: dict[str, dict[str, Any]] = field(default_factory=dict)
    transfers: dict[str, Transfer] = field(default_factory=dict)


class Switch:
    def __init__(self, state: State):
        self.state = state
        self.books = _Books()
        state.on_reset(self._clear)

    def _clear(self) -> None:
        self.books = _Books()
        for bank in ("bluebank", "greenwallet"):
            self.books.participants[bank] = Participant(bank, None)
        inbox = f"{self.state.settings.base_url}/_pocket/inbox"
        self.books.participants["testbank"] = Participant("testbank", inbox)

    # -- participants -----------------------------------------------------------

    def register(self, body: dict[str, Any]) -> dict[str, Any]:
        fsp_id, url = body.get("fspId"), body.get("callbackUrl")
        if not isinstance(fsp_id, str) or not 1 <= len(fsp_id) <= 32:
            raise SwitchError("3100", "fspId must be text of 1 to 32 characters")
        existing = self.books.participants.get(fsp_id)
        if existing and existing.callback_url is None:
            raise SwitchError("3100", f"{fsp_id} is played by pocketdpi")
        if not isinstance(url, str) or not url.startswith(("http://", "https://")):
            raise SwitchError("3100", "callbackUrl must be an http(s) address")
        try:
            liquidity = Decimal(str(body.get("liquidity", "1000000")))
        except ArithmeticError:
            raise SwitchError("3100", "liquidity must be a number") from None
        participant = Participant(fsp_id, url.rstrip("/"), liquidity)
        self.books.participants[fsp_id] = participant
        return participant.public()

    def _participant(self, fsp_id: Any, code: str) -> Participant:
        known = isinstance(fsp_id, str)
        participant = self.books.participants.get(fsp_id) if known else None
        if participant is None:
            raise SwitchError(code, f"FSP {fsp_id!r} is not registered")
        return participant

    # -- talking to banks -------------------------------------------------------

    def _send(self, method: str, to: str, source: str, path: str, body: Any, resource: str) -> None:
        url = self.books.participants[to].callback_url
        if url is None:
            return  # pocketdpi plays this bank and has already acted
        media = f"application/vnd.interoperability.{resource}+json;version=1.1"
        headers = {
            "content-type": media,
            "date": formatdate(usegmt=True),
            "fspiop-source": source,
            "fspiop-destination": to,
        }
        if method in ("GET", "POST"):
            headers["accept"] = media
        self.state.deliver(method, url + path, body, headers)

    def _fail(self, to: str, path: str, error: SwitchError, resource: str) -> None:
        self._send("PUT", to, "switch", f"{path}/error", error.body(), resource)

    # -- reading requests -------------------------------------------------------

    def _check_headers(self, request: Request, resource: str) -> Participant:
        headers = request.headers
        for name in ("date", "fspiop-source", "content-type"):
            if name not in headers:
                raise SwitchError("3102", f"Missing mandatory header {name}")
        wanted = ["content-type"]
        if request.method in ("GET", "POST"):
            wanted.append("accept")
            if "accept" not in headers:
                raise SwitchError("3102", "Missing mandatory header accept")
        for name in wanted:
            match = _MEDIA.match(headers[name].replace(" ", ""))
            if not match or match[1].lower() != resource.lower():
                expected = f"application/vnd.interoperability.{resource}+json;version=1.1"
                raise SwitchError("3101", f"{name} must be {expected}")
            version = match[2]
            if version and version.split(".")[0] != "1":
                raise SwitchError("3001", "Only FSPIOP version 1 is supported", 406)
        return self._participant(headers["fspiop-source"], "3202")

    async def _body(self, request: Request, required: tuple[str, ...]) -> dict[str, Any]:
        try:
            body = read_strict_json(await request.body())
        except ValueError:
            raise SwitchError("3101", "The body is not valid JSON") from None
        if not isinstance(body, dict):
            raise SwitchError("3101", "The body must be a JSON object")
        for name in required:
            if body.get(name) in (None, "", {}):
                raise SwitchError("3102", f"Missing mandatory element {name}")
        return body

    def _money(self, money: Any) -> Decimal:
        if not isinstance(money, dict) or not _AMOUNT.match(str(money.get("amount", ""))):
            raise SwitchError("3100", 'amount must look like {"currency": "USD", "amount": "12.5"}')
        if money.get("currency") != self.state.settings.currency:
            raise SwitchError("3100", f"Only {self.state.settings.currency} is supported")
        amount = Decimal(money["amount"])
        if amount <= 0 or amount != round(amount, 2):
            raise SwitchError("3100", "amount must be above 0 with at most two decimals")
        return amount

    # -- parties ----------------------------------------------------------------

    def _find_party(self, id_type: str, identifier: str) -> Person | None:
        world = self.state.world
        if id_type == "MSISDN":
            return world.by_phone(identifier)
        if id_type == "PERSONAL_ID":
            return world.people.get(identifier)
        if id_type == "EMAIL":
            return next((p for p in world.people.values() if p.email == identifier), None)
        if id_type == "ACCOUNT_ID":
            account = world.accounts.get(identifier)
            return world.people.get(account.owner_uin or "") if account else None
        raise SwitchError("3100", f"Party type must be one of {', '.join(_ID_TYPES)}")

    def _home_bank(self, id_type: str, identifier: str) -> tuple[str, Person | None]:
        """The bank that holds this party, and the person if pocketdpi plays that bank."""
        registered = self.books.parties.get((id_type, identifier))
        if registered:
            return registered, None
        person = self._find_party(id_type, identifier)
        fa = self.state.world.mapper.get(person.uin) if person else None
        if person is None or fa is None:
            raise SwitchError("3204", f"No party with {id_type} {identifier}")
        return self.state.world.accounts[fa].fsp, person

    async def participants_by_party(self, request: Request) -> Response:
        source = self._check_headers(request, "participants")
        id_type, identifier = request.path_params["type"], request.path_params["id"]
        path = f"/participants/{id_type}/{identifier}"
        if request.method == "POST":
            body = await self._body(request, ("fspId",))
            self._participant(body["fspId"], "3203")
            self.books.parties[id_type, identifier] = body["fspId"]
            answer = {"fspId": body["fspId"]}
            self._send("PUT", source.fsp_id, "switch", path, answer, "participants")
            return Response(status_code=202)
        try:
            bank, _ = self._home_bank(id_type, identifier)
            self._send("PUT", source.fsp_id, "switch", path, {"fspId": bank}, "participants")
        except SwitchError as error:
            self._fail(source.fsp_id, path, error, "participants")
        return Response(status_code=202)

    async def parties(self, request: Request) -> Response:
        source = self._check_headers(request, "parties")
        id_type, identifier = request.path_params["type"], request.path_params["id"]
        path = f"/parties/{id_type}/{identifier}"
        if request.method == "PUT":
            return await self._pass_on(request, source, path, "parties")
        try:
            bank, person = self._home_bank(id_type, identifier)
            if person is None:
                self._send("GET", bank, source.fsp_id, path, None, "parties")
                return Response(status_code=202)
            party = {
                "partyIdInfo": {
                    "partyIdType": id_type,
                    "partyIdentifier": identifier,
                    "fspId": bank,
                },
                "name": person.name,
                "personalInfo": {
                    "complexName": {"firstName": person.given_name, "lastName": person.surname},
                    "dateOfBirth": person.birth_date.isoformat(),
                },
            }
            self._send("PUT", source.fsp_id, bank, path, {"party": party}, "parties")
        except SwitchError as error:
            self._fail(source.fsp_id, path, error, "parties")
        return Response(status_code=202)

    async def _pass_on(
        self, request: Request, source: Participant, path: str, resource: str
    ) -> Response:
        """Hand a bank's callback to the bank it is meant for."""
        destination = self._participant(request.headers.get("fspiop-destination"), "3201")
        body = await self._body(request, ())
        self._send("PUT", destination.fsp_id, source.fsp_id, path, body, resource)
        return Response(status_code=200)

    async def pass_on_error(self, request: Request) -> Response:
        resource = request.url.path.split("/switch/", 1)[1].split("/", 1)[0]
        source = self._check_headers(request, resource)
        path = request.url.path.split("/switch", 1)[1]
        if resource == "transfers":
            return await self._transfer_refused(request, source)
        return await self._pass_on(request, source, path, resource)

    # -- quotes -----------------------------------------------------------------

    async def post_quote(self, request: Request) -> Response:
        source = self._check_headers(request, "quotes")
        needed = ("quoteId", "transactionId", "payee", "payer", "amountType", "amount",
                  "transactionType")  # fmt: skip
        body = await self._body(request, needed)
        quote_id = body["quoteId"]
        for name in ("quoteId", "transactionId"):
            if not _UUID.match(str(body[name])):
                raise SwitchError("3100", f"{name} must be a lower-case UUID")
        if body["amountType"] not in ("SEND", "RECEIVE"):
            raise SwitchError("3100", "amountType must be SEND or RECEIVE")
        amount = self._money(body["amount"])
        path = f"/quotes/{quote_id}"
        known = self.books.quotes.get(quote_id)
        if known and known["request"] != body:
            self._fail(source.fsp_id, path, SwitchError("3106", "Modified request"), "quotes")
            return Response(status_code=202)
        try:
            bank = self._participant(request.headers.get("fspiop-destination"), "3203")
            if bank.callback_url is not None:
                self.books.quotes[quote_id] = {"request": body, "answer": None}
                self._send("POST", bank.fsp_id, source.fsp_id, "/quotes", body, "quotes")
                return Response(status_code=202)
            answer = known["answer"] if known else self._quote(body, amount, bank.fsp_id)
            self.books.quotes[quote_id] = {"request": body, "answer": answer}
            self._send("PUT", source.fsp_id, bank.fsp_id, path, answer, "quotes")
        except SwitchError as error:
            self._fail(source.fsp_id, path, error, "quotes")
        return Response(status_code=202)

    def _payee_account(self, party: Any, bank: str) -> tuple[Person, str]:
        info = party.get("partyIdInfo") if isinstance(party, dict) else None
        if not isinstance(info, dict):
            raise SwitchError("3102", "Missing mandatory element payee.partyIdInfo")
        person = self._find_party(
            str(info.get("partyIdType")), str(info.get("partyIdentifier", "")).lstrip("+")
        )
        fa = self.state.world.mapper.get(person.uin) if person else None
        if person is None or fa is None or not fa.endswith(f"@{bank}"):
            raise SwitchError("3204", f"{bank} has no such party")
        return person, fa

    def _quote(self, body: dict[str, Any], amount: Decimal, bank: str) -> dict[str, Any]:
        """What the payee's bank answers. pocketdpi's banks charge nothing."""
        _, fa = self._payee_account(body["payee"], bank)
        money = check_payee(self.state, fa, amount)
        if money.problem:
            raise SwitchError("5200" if money.problem == "limit" else "5103", money.detail)
        kept = ("transactionId", "quoteId", "payee", "payer", "transactionType", "note")
        transaction = {name: body[name] for name in kept if name in body}
        transaction["amount"] = body["amount"]
        address = f"g.zz.{bank}.{fa.partition(':')[2].partition('@')[0]}"
        packet = ilp_packet(amount, address, transaction)
        return {
            "transferAmount": body["amount"],
            "payeeReceiveAmount": body["amount"],
            "expiration": iso(now() + timedelta(minutes=10)),
            "ilpPacket": packet,
            "condition": condition_for(fulfilment_for(packet)),
        }

    async def quote(self, request: Request) -> Response:
        source = self._check_headers(request, "quotes")
        quote_id = request.path_params["id"]
        path = f"/quotes/{quote_id}"
        if request.method == "PUT":
            return await self._pass_on(request, source, path, "quotes")
        known = self.books.quotes.get(quote_id)
        if known and known["answer"]:
            self._send("PUT", source.fsp_id, "switch", path, known["answer"], "quotes")
        else:
            self._fail(source.fsp_id, path, SwitchError("3205", "Quote ID not found"), "quotes")
        return Response(status_code=202)

    # -- transfers --------------------------------------------------------------

    async def post_transfer(self, request: Request) -> Response:
        source = self._check_headers(request, "transfers")
        needed = ("transferId", "payeeFsp", "payerFsp", "amount", "ilpPacket", "condition",
                  "expiration")  # fmt: skip
        body = await self._body(request, needed)
        transfer_id = body["transferId"]
        for name in ("ilpPacket", "condition"):
            if not isinstance(body[name], str):
                raise SwitchError("3100", f"{name} must be text")
        if not _UUID.match(str(transfer_id)):
            raise SwitchError("3100", "transferId must be a lower-case UUID")
        amount = self._money(body["amount"])
        if body["payerFsp"] != source.fsp_id:
            raise SwitchError("3100", "payerFsp must be the same as FSPIOP-Source")
        expires = parse_time(body["expiration"])
        if expires is None:
            raise SwitchError("3100", "expiration must be an ISO 8601 date and time")
        path = f"/transfers/{transfer_id}"

        known = self.books.transfers.get(transfer_id)
        if known:
            if known.body != body:
                error = SwitchError("3106", "Modified request")
                self._fail(source.fsp_id, path, error, "transfers")
            elif known.state != "RESERVED":
                self._report(transfer_id, known, source.fsp_id)
            return Response(status_code=202)  # a resend never moves money twice

        try:
            payee = self._participant(body["payeeFsp"], "3203")
            if expires <= now():
                raise SwitchError("3303", "Transfer expired")
            if source.position + amount > source.liquidity:
                raise SwitchError("4001", "Payer FSP insufficient liquidity")
        except SwitchError as error:
            self._fail(source.fsp_id, path, error, "transfers")
            return Response(status_code=202)

        transfer = Transfer(body, source.fsp_id, payee.fsp_id, amount)
        self.books.transfers[transfer_id] = transfer
        source.position += amount
        if payee.callback_url is None:
            self._play_payee(transfer_id, transfer)
        else:
            self._send("POST", payee.fsp_id, source.fsp_id, "/transfers", body, "transfers")
            self.state.later(
                (expires - now()).total_seconds(),
                lambda: self._abort(transfer_id, SwitchError("3303", "Transfer expired")),
            )
        return Response(status_code=202)

    def _play_payee(self, transfer_id: str, transfer: Transfer) -> None:
        """Do what the payee's bank does: check the packet, credit, and fulfil."""
        packet, bank = transfer.body["ilpPacket"], transfer.payee
        try:
            quote = next(
                (
                    q["request"]
                    for q in self.books.quotes.values()
                    if q["answer"] and q["answer"]["ilpPacket"] == packet
                ),
                None,
            )
            secret = fulfilment_for(packet)
            if quote is None or condition_for(secret) != transfer.body["condition"]:
                raise SwitchError("5103", "The packet or condition does not match a quote")
            if Decimal(quote["amount"]["amount"]) != transfer.amount:
                raise SwitchError("5103", "The amount is not the quoted amount")
            _, fa = self._payee_account(quote["payee"], bank)
            money = check_payee(self.state, fa, transfer.amount)
            if money.problem:
                raise SwitchError("5200" if money.problem == "limit" else "5104", money.detail)
        except SwitchError as error:
            self._abort(transfer_id, error)
            return
        payment = self.state.credit(transfer_id, transfer.payer, fa, transfer.amount, "fspiop")

        def finish() -> None:
            if payment.status != "done":
                self.state.later(0.05, finish)
                return
            drop = self.state.world.accounts[fa].drop_callback
            self._commit(transfer_id, b64u(secret), tell_payer=not drop)

        finish()

    def _commit(self, transfer_id: str, fulfilment: str, tell_payer: bool = True) -> None:
        transfer = self.books.transfers[transfer_id]
        transfer.state, transfer.fulfilment = "COMMITTED", fulfilment
        transfer.completed_at = now()
        self.books.participants[transfer.payee].position -= transfer.amount
        if tell_payer:
            self._report(transfer_id, transfer, transfer.payer)
        else:
            self.state.log(
                "dropped", reason="Test person: the callback is lost", transfer=transfer_id
            )

    def _abort(self, transfer_id: str, error: SwitchError) -> None:
        transfer = self.books.transfers[transfer_id]
        if transfer.state != "RESERVED":
            return
        transfer.state, transfer.error, transfer.completed_at = "ABORTED", error, now()
        self.books.participants[transfer.payer].position -= transfer.amount
        self._report(transfer_id, transfer, transfer.payer)

    def _report(self, transfer_id: str, transfer: Transfer, to: str) -> None:
        path = f"/transfers/{transfer_id}"
        if transfer.error:
            self._fail(to, path, transfer.error, "transfers")
        else:
            self._send("PUT", to, transfer.payee, path, transfer.public(), "transfers")

    async def transfer(self, request: Request) -> Response:
        source = self._check_headers(request, "transfers")
        transfer_id = request.path_params["id"]
        transfer = self.books.transfers.get(transfer_id)
        if request.method == "GET":
            if transfer and source.fsp_id in (transfer.payer, transfer.payee):
                self._report(transfer_id, transfer, source.fsp_id)
            else:
                error = SwitchError("3208", "Transfer ID not found")
                self._fail(source.fsp_id, f"/transfers/{transfer_id}", error, "transfers")
            return Response(status_code=202)

        body = await self._body(request, ("transferState",))
        if transfer is None or transfer.payee != source.fsp_id:
            raise SwitchError("3208", "Transfer ID not found", 404)
        if transfer.state != "RESERVED":
            return Response(status_code=200)
        if body["transferState"] == "ABORTED":
            self._abort(transfer_id, SwitchError("5104", "Payee rejected transaction"))
            return Response(status_code=200)
        fulfilment = str(body.get("fulfilment", ""))
        try:
            valid = condition_for(b64u_decode(fulfilment)) == transfer.body["condition"]
        except JoseError:
            valid = False
        if not valid:
            self._abort(transfer_id, SwitchError("3100", "The fulfilment does not match"))
            raise SwitchError("3100", "The fulfilment does not match the condition")
        self._commit(transfer_id, fulfilment)
        if body["transferState"] == "RESERVED":  # version 1.1: the payee wants a commit notice
            notice = {"transferState": "COMMITTED", "completedTimestamp": iso()}
            path = f"/transfers/{transfer_id}"
            self._send("PATCH", source.fsp_id, "switch", path, notice, "transfers")
        return Response(status_code=200)

    async def _transfer_refused(self, request: Request, source: Participant) -> Response:
        transfer_id = request.path_params["id"]
        transfer = self.books.transfers.get(transfer_id)
        if transfer is None or transfer.payee != source.fsp_id:
            raise SwitchError("3208", "Transfer ID not found", 404)
        info = (await self._body(request, ("errorInformation",)))["errorInformation"]
        code = str(info.get("errorCode", "5000")) if isinstance(info, dict) else "5000"
        text = str(info.get("errorDescription", "Payee refused")) if isinstance(info, dict) else ""
        self._abort(transfer_id, SwitchError(code, text or "Payee refused"))
        return Response(status_code=200)

    # -- routes -----------------------------------------------------------------

    def routes(self) -> list[Route]:
        def guarded(handler: Any) -> Any:
            async def endpoint(request: Request) -> Response:
                try:
                    return await handler(request)
                except SwitchError as error:
                    return JSONResponse(error.body(), error.status)

            return endpoint

        table: list[tuple[str, Any, list[str]]] = [
            ("/participants/{type}/{id}", self.participants_by_party, ["GET", "POST"]),
            ("/parties/{type}/{id}", self.parties, ["GET", "PUT"]),
            ("/parties/{type}/{id}/error", self.pass_on_error, ["PUT"]),
            ("/quotes", self.post_quote, ["POST"]),
            ("/quotes/{id}", self.quote, ["GET", "PUT"]),
            ("/quotes/{id}/error", self.pass_on_error, ["PUT"]),
            ("/transfers", self.post_transfer, ["POST"]),
            ("/transfers/{id}", self.transfer, ["GET", "PUT"]),
            ("/transfers/{id}/error", self.pass_on_error, ["PUT"]),
        ]
        return [
            Route(f"/switch{path}", guarded(handler), methods=methods)
            for path, handler, methods in table
        ]
