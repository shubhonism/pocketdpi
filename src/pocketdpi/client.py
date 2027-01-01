"""A small client for a running pocketdpi.

It writes the envelopes, headers and packets for you, so the demo, the MCP
server and your tests can say what they mean. Your own application should talk
to the HTTP APIs directly: that is the point of pocketdpi.
"""

from __future__ import annotations

import time
import uuid
from email.utils import formatdate
from typing import Any

import httpx

from .jose import SigningKey
from .state import iso
from .world import TREASURY

ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


class Pocket:
    def __init__(self, url: str = "http://127.0.0.1:8374", token: str | None = None):
        self.url = url.rstrip("/")
        headers = {"authorization": f"Bearer {token}"} if token else {}
        # The server is local, so proxy settings are ignored on purpose.
        self.http = httpx.Client(base_url=self.url, timeout=30, trust_env=False, headers=headers)

    def __enter__(self) -> Pocket:
        return self

    def __exit__(self, *_: object) -> None:
        self.http.close()

    # -- the server itself ------------------------------------------------------

    def _get(self, path: str, **params: Any) -> Any:
        return self.http.get(path, params=params).raise_for_status().json()

    def info(self) -> dict[str, Any]:
        return self._get("/_pocket/info")

    def people(self, everyone: bool = False) -> list[dict[str, Any]]:
        return self._get("/_pocket/people", **({"all": 1} if everyone else {}))

    def person(self, name: str) -> dict[str, Any]:
        """A test person by name, for example pocket.person("Amina Diallo")."""
        return next(person for person in self.people(everyone=True) if person["name"] == name)

    def change_person(self, uin: str, **changes: Any) -> None:
        """Set a person's caseworker note or death_date."""
        self.http.patch(f"/_pocket/people/{uin}", json=changes).raise_for_status()

    def payments(self) -> list[dict[str, Any]]:
        return self._get("/_pocket/payments")

    def events(self, after: int = 0) -> list[dict[str, Any]]:
        return self._get("/_pocket/events", after=after)

    def reset(self, **options: int) -> None:
        self.http.post("/_pocket/reset", json=options).raise_for_status()

    def fault(
        self, path: str, status: int | None = None, delay_ms: int = 0, times: int = 1
    ) -> None:
        body = {"path": path, "status": status, "delay_ms": delay_ms, "times": times}
        self.http.post("/_pocket/faults", json=body).raise_for_status()

    def register_bank(self, fsp_id: str, callback_url: str, liquidity: str = "1000000") -> None:
        body = {"fspId": fsp_id, "callbackUrl": callback_url, "liquidity": liquidity}
        self.http.post("/_pocket/participants", json=body).raise_for_status()

    @property
    def inbox_url(self) -> str:
        return f"{self.url}/_pocket/inbox"

    def inbox(self) -> list[dict[str, Any]]:
        return self._get("/_pocket/inbox")

    def wait_for(self, path_part: str, timeout: float = 5) -> dict[str, Any]:
        """The newest callback in the inbox whose path contains this text."""
        deadline = time.monotonic() + timeout
        while True:
            for callback in reversed(self.inbox()):
                if path_part in callback["path"]:
                    return callback
            if time.monotonic() > deadline:
                raise TimeoutError(f"No callback with {path_part!r} arrived in {timeout} seconds")
            time.sleep(0.02)

    # -- registries, mapper and G2P payments ------------------------------------

    def call(
        self, path: str, action: str, message: dict[str, Any], sender_uri: str | None = None
    ) -> dict[str, Any]:
        """Send one message in the SPDCI and G2P Connect envelope."""
        header = {
            "version": "1.0.0",
            "message_id": str(uuid.uuid4()),
            "message_ts": iso(),
            "action": action,
            "sender_id": "test.example.org",
            "total_count": 1,
        }
        if sender_uri:
            header["sender_uri"] = sender_uri
        body = {"header": header, "message": {"transaction_id": uuid.uuid4().hex, **message}}
        response = self.http.post(path, json=body)
        response.raise_for_status()
        return response.json()

    def search(self, registry: str = "social", **criteria: Any) -> dict[str, Any]:
        """One synchronous search. Returns the search_response entry."""
        request = {
            "reference_id": uuid.uuid4().hex,
            "timestamp": iso(),
            "search_criteria": criteria,
        }
        reply = self.call(
            f"/{registry}/registry/sync/search", "search", {"search_request": [request]}
        )
        return reply["message"]["search_response"][0]

    def find_by_id(self, uin: str, registry: str = "social") -> dict[str, Any] | None:
        query = {"type": "UIN", "value": uin}
        answer = self.search(registry, query_type="idtype-value", query=query)
        records = answer["data"]["reg_records"]
        return records[0] if records else None

    def resolve(self, uin: str) -> dict[str, Any]:
        request = {
            "reference_id": uuid.uuid4().hex,
            "timestamp": iso(),
            "id": f"uin:{uin}@nid",
            "scope": "details",
        }
        reply = self.call("/mapper/sync/resolve", "resolve", {"resolve_request": [request]})
        return reply["message"]["resolve_response"][0]

    def disburse(
        self, payee_fa: str, amount: str, reference: str | None = None, payer_fa: str = TREASURY
    ) -> dict[str, Any]:
        """One government-to-person payment. Returns its status entry."""
        order = {
            "reference_id": reference or uuid.uuid4().hex,
            "payer_fa": payer_fa,
            "payee_fa": payee_fa,
            "amount": amount,
        }
        reply = self.call("/disburse/sync/disburse", "disburse", {"disbursements": [order]})
        return reply["message"]["disbursements_status"][0]

    def disbursement_status(self, reference: str) -> dict[str, Any] | None:
        request = {
            "reference_id": uuid.uuid4().hex,
            "txn_type": "disburse",
            "attribute_type": "reference_id_list",
            "attribute_value": [reference],
        }
        try:
            reply = self.call(
                "/disburse/sync/txn/status", "txn-status", {"txnstatus_request": request}
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code == 404:
                return None
            raise
        return reply["message"]["txnstatus_response"]["txn_status"]["disbursements_status"][0]

    # -- the payment switch -----------------------------------------------------

    def switch(
        self, method: str, path: str, body: Any = None, source: str = "testbank", to: str = ""
    ) -> httpx.Response:
        """One FSPIOP request with the headers the API definition asks for."""
        resource = path.strip("/").split("/", 1)[0]
        media = f"application/vnd.interoperability.{resource}+json;version=1.1"
        headers = {
            "accept": media,
            "content-type": media,
            "date": formatdate(usegmt=True),
            "fspiop-source": source,
        }
        if to:
            headers["fspiop-destination"] = to
        return self.http.request(method, f"/switch{path}", json=body, headers=headers)

    def quote_body(
        self, party: dict[str, Any], amount: str, currency: str = "USD"
    ) -> dict[str, Any]:
        return {
            "quoteId": str(uuid.uuid4()),
            "transactionId": str(uuid.uuid4()),
            "payee": party,
            "payer": {
                "partyIdInfo": {
                    "partyIdType": "MSISDN",
                    "partyIdentifier": "99900000000",
                    "fspId": "testbank",
                }
            },
            "amountType": "RECEIVE",
            "amount": {"currency": currency, "amount": amount},
            "transactionType": {
                "scenario": "TRANSFER",
                "initiator": "PAYER",
                "initiatorType": "CONSUMER",
            },
        }

    def transfer_body(
        self, quote: dict[str, Any], payee_fsp: str, expiration: str, payer_fsp: str = "testbank"
    ) -> dict[str, Any]:
        return {
            "transferId": str(uuid.uuid4()),
            "payerFsp": payer_fsp,
            "payeeFsp": payee_fsp,
            "amount": quote["transferAmount"],
            "ilpPacket": quote["ilpPacket"],
            "condition": quote["condition"],
            "expiration": expiration,
        }

    # -- sign-in ----------------------------------------------------------------

    def sign_in(self, uin: str, scope: str = "openid profile") -> dict[str, Any]:
        """The whole eSignet flow as the demo client, without opening the pages."""
        demo = self._get("/_pocket/demo-client")
        config = self._get("/v1/esignet/.well-known/openid-configuration")
        redirect_uri = "http://localhost/callback"
        params = {
            "client_id": demo["client_id"],
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": scope,
            "nonce": uuid.uuid4().hex,
            "pocket_login": uin,
        }
        redirect = self.http.get(config["authorization_endpoint"], params=params)
        answer = httpx.URL(redirect.headers["location"]).params
        if "code" not in answer:
            raise PermissionError(answer.get("error", "sign-in failed"))
        issued = int(time.time())
        assertion = SigningKey.from_jwk(demo["private_key"]).sign(
            {
                "iss": demo["client_id"],
                "sub": demo["client_id"],
                "aud": config["token_endpoint"],
                "iat": issued,
                "exp": issued + 60,
                "jti": uuid.uuid4().hex,
            }
        )
        form = {
            "grant_type": "authorization_code",
            "code": answer["code"],
            "redirect_uri": redirect_uri,
            "client_assertion_type": ASSERTION_TYPE,
            "client_assertion": assertion,
        }
        tokens = self.http.post(config["token_endpoint"], data=form).raise_for_status().json()
        bearer = {"authorization": f"Bearer {tokens['access_token']}"}
        userinfo = self.http.get(config["userinfo_endpoint"], headers=bearer).raise_for_status()
        return {**tokens, "userinfo": userinfo.text, "nonce": params["nonce"]}
