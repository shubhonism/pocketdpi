"""Take valid requests, spoil one part, and make sure the server still answers sensibly."""

from __future__ import annotations

import copy
import json

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from test_switch import party_of, soon

JUNK = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(-5, 10**30),
    st.floats(),
    st.text(max_size=12),
    st.just([]),
    st.just({}),
    st.just([{}]),
    st.just([[1]]),
    st.just({"a": ["b"]}),
)


def paths(node, here=()):
    """The address of every value inside a JSON document."""
    yield here
    if isinstance(node, (dict, list)):
        for key, child in node.items() if isinstance(node, dict) else enumerate(node):
            yield from paths(child, (*here, key))


def replace(document, path, value):
    if not path:
        return value
    document = copy.deepcopy(document)
    node = document
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value
    return document


def requests(pocket):
    """One good request for every kind of call."""
    stamp = {"reference_id": "1", "timestamp": "2026-06-01T10:00:00Z"}
    amina = pocket.person("Amina Diallo")
    person, fa = f"uin:{amina['uin']}@nid", amina["account"]
    expression = {"attribute_name": "age", "operator": "in", "attribute_value": [1, 2]}
    criteria = {
        "query_type": "predicate",
        "query": [{"seq_num": 1, "expression1": expression, "condition": "or",
                   "expression2": {**expression, "operator": "gt", "attribute_value": 3}}],
        "sort": [{"attribute_name": "name", "sort_order": "asc"}],
        "pagination": {"page_size": 5, "page_number": 1},
    }  # fmt: skip
    status = {"reference_id": "1", "txn_type": "search", "attribute_type": "reference_id_list",
              "attribute_value": ["1"]}  # fmt: skip
    order = {"reference_id": "1", "payer_fa": "account:relief-fund@treasury", "payee_fa": fa,
             "amount": "1.00", "scheduled_timestamp": "2099-01-01T00:00:00Z"}  # fmt: skip
    for path, action, message in (
        ("/social/registry/sync/search", "search",
         {"search_request": [{**stamp, "search_criteria": criteria}]}),
        ("/civil/registry/search", "search",
         {"search_request": [{**stamp, "search_criteria": criteria}]}),
        ("/social/registry/sync/txn/status", "txn-status", {"txnstatus_request": status}),
        ("/mapper/sync/resolve", "resolve", {"resolve_request": [{**stamp, "id": person}]}),
        ("/mapper/sync/update", "update", {"update_request": [{**stamp, "id": person, "fa": fa}]}),
        ("/mapper/sync/unlink", "unlink", {"unlink_request": [{**stamp, "id": person}]}),
        ("/disburse", "disburse", {"disbursements": [order]}),
        ("/disburse/sync/txn/status", "txn-status", {"txnstatus_request": status}),
    ):  # fmt: skip
        header = {"version": "1.0.0", "message_id": "1", "message_ts": stamp["timestamp"],
                  "action": action, "sender_id": "me", "total_count": 1,
                  "sender_uri": pocket.inbox_url}  # fmt: skip
        yield path, {"header": header, "message": {"transaction_id": "1", **message}}
    quote = pocket.quote_body(party_of(amina, "bluebank"), "5")
    yield "/quotes", quote
    answer = {"transferAmount": quote["amount"], "ilpPacket": "AA", "condition": "AA"}
    yield "/transfers", pocket.transfer_body(answer, "bluebank", soon())
    yield "/participants/MSISDN/1", {"fspId": "testbank"}
    client = {"clientId": "c", "clientName": "c", "relyingPartyId": "c", "userClaims": ["name"],
              "redirectUris": ["https://app.example.org"], "additionalConfig": {},
              "publicKey": {"kty": "RSA", "n": "AQAB", "e": "AQAB"}}  # fmt: skip
    yield "/v1/esignet/client-mgmt/client", {"request": client}
    yield "/_pocket/faults", {"path": "/nowhere", "status": 500, "delay_ms": 0, "times": 1}
    yield "/_pocket/participants", {"fspId": "b", "callbackUrl": "http://127.0.0.1:9"}
    yield "/_pocket/reset", {"seed": 1, "people": 20}


def post(pocket, path, text):
    """Send a body exactly as it is, even if it isn't valid JSON."""
    headers = {}
    if path.startswith(("/quotes", "/transfers", "/participants")):
        media = f"application/vnd.interoperability.{path.split('/')[1]}+json;version=1.1"
        headers = {"accept": media, "content-type": media, "date": "now",
                   "fspiop-source": "testbank", "fspiop-destination": "bluebank"}  # fmt: skip
        path = f"/switch{path}"
    return pocket.http.post(path, content=text, headers=headers)


@pytest.mark.parametrize("number", ["NaN", "Infinity", "-Infinity", "1e999"])
def test_numbers_that_are_not_json(pocketdpi, number):
    for path, body in requests(pocketdpi):
        spoiled = json.dumps({**body, "extra": "here"}).replace('"here"', number)
        assert post(pocketdpi, path, spoiled).status_code in (200, 400), path
    # Most answer 400. Client registration reports errors with 200, as eSignet does.
    search = json.dumps(dict(requests(pocketdpi))["/social/registry/sync/search"])
    assert post(pocketdpi, "/social/registry/sync/search",
                search.replace('"total_count": 1', f'"total_count": {number}')
                ).status_code == 400  # fmt: skip


@settings(
    max_examples=400, deadline=None, suppress_health_check=[HealthCheck.function_scoped_fixture]
)
@given(data=st.data())
def test_no_request_breaks_the_server(pocketdpi, data):
    pocketdpi.reset(people=20)
    path, body = data.draw(st.sampled_from(list(requests(pocketdpi))))
    spoiled = replace(body, data.draw(st.sampled_from(list(paths(body)))), data.draw(JUNK))
    reply = post(pocketdpi, path, json.dumps(spoiled))  # may hold NaN or Infinity, on purpose
    assert reply.status_code < 500, (path, spoiled, reply.text)
    # Whatever was asked, money and people stay consistent.
    for payment in pocketdpi.payments():
        assert float(payment["amount"]) > 0


@pytest.mark.parametrize("path", ["/_pocket/events?after=soon", "/nowhere", "/disburse"])
def test_bad_addresses(pocketdpi, path):
    assert 400 <= pocketdpi.http.get(path).status_code < 500
