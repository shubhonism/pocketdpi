"""Check what pocketdpi sends against the published API files.

The files come from the projects themselves, at the commits pinned in
scripts/fetch_specs.sh. Run that script first, or these tests are skipped.
Where a published file contradicts itself, the exception is listed here, in
KNOWN_MISTAKES, with the reason.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import jsonschema
import pytest
import yaml
from test_identity import App
from test_switch import party_of, soon

from pocketdpi.server import running
from pocketdpi.state import Settings

SPECS = Path(__file__).parent.parent / "specs"
SOCIAL = "spdci/release/yaml/social_api_v1.0.0.yaml"
CIVIL = "spdci/release/yaml/crvs_api_v1.0.0.yaml"
MAPPER = "g2p-connect/release/yaml/mapper_core_api_v1.0.0.yaml"
DISBURSE = "g2p-connect/release/yaml/disburse_core_api_v1.0.0.yaml"
FSPIOP = "mojaloop/fspiop-api/documents/v1.1-document-set/fspiop-v1.1-openapi3.yaml"
ESIGNET = "esignet/docs/esignet-openapi.yaml"

pytestmark = [
    pytest.mark.specs,
    pytest.mark.skipif(not SPECS.exists(), reason="run scripts/fetch_specs.sh first"),
]

KNOWN_MISTAKES = {
    "action": "The synchronous G2P Connect calls all list another call's action name, such as "
    "on-search for a payment. pocketdpi uses the name from the asynchronous call.",
    "disburemsents": "The payment request requires a field called disburemsents, a typing mistake "
    "for the disbursements field it defines.",
    "broken $ref": "Two references inside SPDCI search requests point to places that don't exist.",
}


FORMATS = jsonschema.FormatChecker(())


@FORMATS.checks("date-time")
def _is_date_time(value: Any) -> bool:
    """RFC 3339: date, time and an offset."""
    pattern = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|[+-]\d\d:\d\d)"
    return not isinstance(value, str) or re.fullmatch(pattern, value) is not None


@lru_cache
def load(file: str) -> dict[str, Any]:
    text = (SPECS / file).read_text("utf-8").replace("disburemsents", "disbursements")
    return yaml.safe_load(text)


def _follow(document: dict[str, Any], reference: str) -> Any:
    node: Any = document
    for part in reference.removeprefix("#/").split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        node = node[int(part)] if isinstance(node, list) else node[part]
    return node


def _plain(document: dict[str, Any], node: Any, depth: int = 0) -> Any:
    """Replace every $ref by what it points to, so jsonschema can use the result."""
    assert depth < 60, "a schema refers to itself"
    if isinstance(node, list):
        return [_plain(document, item, depth) for item in node]
    if not isinstance(node, dict):
        return node
    if isinstance(node.get("$ref"), str):
        try:
            target = _follow(document, node["$ref"])
        except (KeyError, IndexError, ValueError):
            return {}  # see KNOWN_MISTAKES["broken $ref"]
        return _plain(document, target, depth + 1)
    return {key: _plain(document, value, depth) for key, value in node.items() if key != "example"}


def check(body: Any, file: str, path: str, method: str, part: str, drop_action: bool = False):
    """Validate a body. part is "request", or the status code of a response."""
    document = load(file)
    operation = document["paths"][path][method]
    responses = {str(status): answer for status, answer in operation["responses"].items()}
    holder = operation["requestBody"] if part == "request" else responses[part]
    content = _plain(document, holder)["content"]
    schema = next(iter(content.values()))["schema"]
    if drop_action:
        for option in schema["properties"]["header"]["allOf"]:
            option.get("properties", {}).pop("action", None)
    errors = jsonschema.Draft202012Validator(schema, format_checker=FORMATS).iter_errors(body)
    worst = jsonschema.exceptions.best_match(errors)
    assert worst is None, f"{worst.json_path}: {worst.message}"


def wrong(body: Any, *args: Any, **options: Any) -> bool:
    try:
        check(body, *args, **options)
    except AssertionError:
        return True
    return False


def last(pocket, url: str) -> dict[str, Any]:
    return next(event for event in reversed(pocket.events()) if url in event["url"])


def test_the_checks_can_fail():
    assert wrong({"header": {}}, SOCIAL, "/registry/sync/search", "post", "default")
    assert wrong({"transferState": "MAYBE"}, FSPIOP, "/transfers/{ID}", "put", "request")


@pytest.mark.parametrize(("registry", "file"), [("social", SOCIAL), ("civil", CIVIL)])
def test_registries(pocketdpi, registry, file):
    uin = pocketdpi.person("Ibrahim Sesay")["uin"]
    clause = {"attribute_name": "sex", "operator": "eq", "attribute_value": "female"}
    for criteria in (
        {"query_type": "idtype-value", "query": {"type": "UIN", "value": uin}},
        {"query_type": "predicate", "query": [{"seq_num": 1, "expression1": clause}],
         "pagination": {"page_size": 5, "page_number": 2},
         "sort": [{"attribute_name": "age", "sort_order": "asc"}]},
        {"query_type": "idtype-value", "query": {"type": "SHOE", "value": "1"}},
    ):  # fmt: skip
        pocketdpi.search(registry, **criteria)
        event = last(pocketdpi, "sync/search")
        check(event["request"], file, "/registry/sync/search", "post", "request")
        check(event["response"], file, "/registry/sync/search", "post", "default")

        entry = event["request"]["message"]["search_request"]
        message = {"transaction_id": "t1", "search_request": entry}
        path = f"/{registry}/registry/search"
        ack = pocketdpi.call(path, "search", message, pocketdpi.inbox_url)
        check(ack, file, "/registry/search", "post", "default")
        callback = pocketdpi.wait_for("/on-search")["body"]
        check(callback, file, "/registry/on-search", "post", "request")

    request = {"reference_id": "s1", "txn_type": "search", "attribute_type": "transaction_id",
               "attribute_value": "t1"}  # fmt: skip
    message = {"txnstatus_request": request}
    reply = pocketdpi.call(f"/{registry}/registry/sync/txn/status", "txn-status", message)
    check(reply, file, "/registry/sync/txn/status", "post", "default")


def test_mapper(pocketdpi):
    amina, joseph = pocketdpi.person("Amina Diallo"), pocketdpi.person("Joseph Banda")
    stamp = {"reference_id": "1", "timestamp": "2026-06-01T10:00:00Z"}
    link = {**stamp, "id": f"uin:{joseph['uin']}@nid", "fa": amina["account"]}
    for verb, entry in (
        ("resolve", {**stamp, "id": f"uin:{amina['uin']}@nid", "scope": "details"}),
        ("resolve", {**stamp, "id": f"uin:{joseph['uin']}@nid"}),
        ("link", link),
        ("link", link),  # refused the second time
        ("update", link),
        ("unlink", {**stamp, "id": link["id"]}),
        ("unlink", {**stamp, "id": link["id"]}),
    ):
        message = {"transaction_id": "t", f"{verb}_request": [entry]}
        pocketdpi.call(f"/mapper/sync/{verb}", verb, message)
        event = last(pocketdpi, f"/mapper/sync/{verb}")
        path = f"/mapper/sync/{verb}"
        check(event["request"], MAPPER, path, "post", "request", drop_action=True)
        check(event["response"], MAPPER, path, "post", "default", drop_action=True)
        ack = pocketdpi.call(f"/mapper/{verb}", verb, message, pocketdpi.inbox_url)
        check(ack, MAPPER, f"/mapper/{verb}", "post", "default")
        callback = pocketdpi.wait_for(f"/on-{verb}")["body"]
        check(callback, MAPPER, f"/mapper/on-{verb}", "post", "request")


def test_disburse(pocketdpi):
    accounts = [p["account"] for p in pocketdpi.people() if p["account"]]
    orders = [
        {"reference_id": f"r{n}", "payer_fa": "account:relief-fund@treasury", "payee_fa": fa,
         "amount": "150.00"} for n, fa in enumerate(accounts)
    ]  # fmt: skip
    daniel = pocketdpi.person("Daniel Fofana")["account"]
    orders = [order for order in orders if order["payee_fa"] != daniel]
    message = {"transaction_id": "t", "disbursements": orders}
    ack = pocketdpi.call("/disburse", "disburse", message, pocketdpi.inbox_url)
    check(last(pocketdpi, "/disburse")["request"], DISBURSE, "/disburse", "post", "request")
    check(ack, DISBURSE, "/disburse", "post", "default")
    callback = pocketdpi.wait_for("/on-disburse")["body"]
    statuses = {entry["status"] for entry in callback["message"]["disbursements_status"]}
    assert statuses == {"succ", "rjct"}
    check(callback, DISBURSE, "/on-disburse", "post", "request")


def test_switch(pocketdpi):
    amina, lucia = pocketdpi.person("Amina Diallo"), pocketdpi.person("Lucia Moreno")
    phone = amina["phone"].lstrip("+")
    pocketdpi.switch("GET", f"/participants/MSISDN/{phone}")
    body = pocketdpi.wait_for("/participants/")["body"]
    check(body, FSPIOP, "/participants/{Type}/{ID}", "put", "request")
    pocketdpi.switch("GET", f"/parties/MSISDN/{phone}")
    body = pocketdpi.wait_for("/parties/")["body"]
    check(body, FSPIOP, "/parties/{Type}/{ID}", "put", "request")
    pocketdpi.switch("GET", "/parties/MSISDN/1")
    body = pocketdpi.wait_for("/parties/MSISDN/1/error")["body"]
    check(body, FSPIOP, "/parties/{Type}/{ID}/error", "put", "request")

    request = pocketdpi.quote_body(party_of(amina, "bluebank"), "12.5")
    check(request, FSPIOP, "/quotes", "post", "request")
    pocketdpi.switch("POST", "/quotes", request, to="bluebank")
    quote = pocketdpi.wait_for("/quotes/")["body"]
    check(quote, FSPIOP, "/quotes/{ID}", "put", "request")
    refused = pocketdpi.quote_body(party_of(lucia, "bluebank"), "12.5")
    pocketdpi.switch("POST", "/quotes", refused, to="bluebank")
    body = pocketdpi.wait_for("/error")["body"]
    check(body, FSPIOP, "/quotes/{ID}/error", "put", "request")

    transfer = pocketdpi.transfer_body(quote, "bluebank", soon())
    check(transfer, FSPIOP, "/transfers", "post", "request")
    pocketdpi.switch("POST", "/transfers", transfer, to="bluebank")
    body = pocketdpi.wait_for("/transfers/")["body"]
    check(body, FSPIOP, "/transfers/{ID}", "put", "request")
    bad = pocketdpi.switch("POST", "/transfers", {})
    check(bad.json(), FSPIOP, "/transfers", "post", "400")


def test_esignet():
    # The OpenAPI file only allows RS256. The project's guide names PS256 as the default.
    with running(Settings(signing_alg="RS256")) as pocket:
        app = App(pocket)
        event = last(pocket, "client-mgmt")
        check(event["request"], ESIGNET, "/client-mgmt/client", "post", "request")
        check(event["response"], ESIGNET, "/client-mgmt/client", "post", "200")
        discovery = {**app.config, "token_endpoint_auth_signing_alg_values_supported": ["RS256"]}
        check(discovery, ESIGNET, "/.well-known/openid-configuration", "get", "200")
        token = app.token(app.code(pocket.person("Amina Diallo")["uin"]))
        check(token.json(), ESIGNET, "/oauth2/token", "post", "200")
