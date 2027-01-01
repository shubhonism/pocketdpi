import time
import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from pocketdpi.jose import b64u, b64u_decode
from pocketdpi.switch import condition_for, ilp_packet, plain


def soon(seconds=30):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat(
        timespec="milliseconds"
    )


def msisdn(person):
    return person["phone"].lstrip("+")


def party_of(person, bank):
    return {
        "partyIdInfo": {
            "partyIdType": "MSISDN",
            "partyIdentifier": msisdn(person),
            "fspId": bank,
        }
    }


def quote_for(pocket, name="Amina Diallo", amount="12.5", bank="bluebank"):
    body = pocket.quote_body(party_of(pocket.person(name), bank), amount)
    assert pocket.switch("POST", "/quotes", body, to=bank).status_code == 202
    return pocket.wait_for(f"/quotes/{body['quoteId']}")


def position(pocket, bank):
    listed = pocket.http.get("/_pocket/participants").json()
    return Decimal(next(p["position"] for p in listed if p["fspId"] == bank))


def test_amount_format():
    assert [plain(Decimal(x)) for x in ("12.50", "100", "100.00", "0.10")] == [
        "12.5", "100", "100", "0.1",
    ]  # fmt: skip


def test_ilp_packet_starts_like_the_published_example():
    """Section 10.4.9 of the API definition pays 99 USD to this address."""
    packet = b64u_decode(ilp_packet(Decimal("99"), "g.se.mobilemoney.msisdn.123456789", {}))
    assert packet.startswith(
        bytes.fromhex("0100000000000026ac21") + b"g.se.mobilemoney.msisdn.123456789"
    )


def test_condition_matches_the_published_example():
    """Listings 43 and 44 of the API definition."""
    fulfilment = b64u_decode("mhPUT9ZAwd-BXLfeSd7-YPh46rBWRNBiTCSWjpku90s")
    assert condition_for(fulfilment) == "fH9pAYDQbmoZLPbvv3CSW2RfjU4jvM4ApG_fqGnR7Xs"


def test_party_lookup(pocketdpi):
    amina = pocketdpi.person("Amina Diallo")
    reply = pocketdpi.switch("GET", f"/parties/MSISDN/{msisdn(amina)}")
    assert (reply.status_code, reply.content) == (202, b"")
    party = pocketdpi.wait_for("/parties/MSISDN/")["body"]["party"]
    assert party["name"] == "Amina Diallo"
    assert party["partyIdInfo"]["fspId"] == "bluebank"
    pocketdpi.switch("GET", "/parties/MSISDN/99900000000")
    error = pocketdpi.wait_for("/parties/MSISDN/99900000000/error")["body"]
    assert error["errorInformation"]["errorCode"] == "3204"


def test_whole_transfer(pocketdpi):
    quote = quote_for(pocketdpi)["body"]
    body = pocketdpi.transfer_body(quote, "bluebank", soon())
    assert pocketdpi.switch("POST", "/transfers", body, to="bluebank").status_code == 202
    result = pocketdpi.wait_for("/transfers/")["body"]
    assert result["transferState"] == "COMMITTED"
    assert condition_for(b64u_decode(result["fulfilment"])) == quote["condition"]
    assert Decimal(pocketdpi.person("Amina Diallo")["balance"]) == Decimal("12.5")
    assert position(pocketdpi, "testbank") == -position(pocketdpi, "bluebank") == Decimal("12.5")

    # The same request again reports the same result and moves nothing.
    pocketdpi.switch("POST", "/transfers", body, to="bluebank")
    changed = {**body, "amount": {"currency": "USD", "amount": "99"}}
    pocketdpi.switch("POST", "/transfers", changed, to="bluebank")
    error = pocketdpi.wait_for("/error")["body"]["errorInformation"]
    assert error["errorCode"] == "3106"
    assert len(pocketdpi.payments()) == 1


@pytest.mark.parametrize(
    ("name", "amount", "bank", "code"),
    [
        ("Lucia Moreno", "5", "bluebank", "5103"),
        ("Tomas Reyes", "150", "greenwallet", "5200"),
        ("Amina Diallo", "5", "greenwallet", "3204"),
    ],
)
def test_refused_quotes(pocketdpi, name, amount, bank, code):
    callback = quote_for(pocketdpi, name, amount, bank)
    assert callback["path"].endswith("/error")
    assert callback["body"]["errorInformation"]["errorCode"] == code


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"amount": {"currency": "USD", "amount": "99"}}, "5103"),
        ({"condition": b64u(bytes(32))}, "5103"),
        ({"ilpPacket": "AQAAAAAAAAA"}, "5103"),
        ({"expiration": "2001-01-01T00:00:00.000Z"}, "3303"),
        ({"payeeFsp": "nobank"}, "3203"),
    ],
)
def test_refused_transfers_leave_no_trace(pocketdpi, changes, code):
    quote = quote_for(pocketdpi)["body"]
    body = {**pocketdpi.transfer_body(quote, "bluebank", soon()), **changes}
    pocketdpi.switch("POST", "/transfers", body, to="bluebank")
    error = pocketdpi.wait_for("/transfers/")["body"]["errorInformation"]
    assert error["errorCode"] == code
    assert pocketdpi.payments() == []
    assert position(pocketdpi, "testbank") == 0


def test_bad_headers_and_bodies(pocketdpi):
    assert pocketdpi.switch("GET", "/parties/MSISDN/1", source="stranger").json()[
        "errorInformation"
    ]["errorCode"] == ("3202")
    headers = {"fspiop-source": "testbank", "date": "now"}
    good = "application/vnd.interoperability.parties+json;version=1.1"
    for extra, status, code in (
        ({"content-type": good}, 400, "3102"),
        ({"content-type": good, "accept": "text/html"}, 400, "3101"),
        ({"content-type": good, "accept": good.replace("1.1", "3.0")}, 406, "3001"),
    ):
        # httpx fills in an accept header by itself, so the first case removes it.
        request = pocketdpi.http.build_request(
            "GET", "/switch/parties/MSISDN/1", headers={**headers, **extra}
        )
        if "accept" not in extra:
            del request.headers["accept"]
        reply = pocketdpi.http.send(request)
        assert (reply.status_code, reply.json()["errorInformation"]["errorCode"]) == (status, code)
    missing = pocketdpi.switch("POST", "/quotes", {"quoteId": "x"}, to="bluebank")
    assert missing.json()["errorInformation"]["errorCode"] == "3102"


def test_liquidity(pocketdpi, listener):
    pocketdpi.register_bank("tinybank", listener.url, liquidity="10")
    body = pocketdpi.quote_body(party_of(pocketdpi.person("Amina Diallo"), "bluebank"), "12.5")
    pocketdpi.switch("POST", "/quotes", body, source="tinybank", to="bluebank")
    quote = listener.wait("PUT", "/quotes/")["body"]
    transfer = pocketdpi.transfer_body(quote, "bluebank", soon(), payer_fsp="tinybank")
    pocketdpi.switch("POST", "/transfers", transfer, source="tinybank", to="bluebank")
    error = listener.wait("PUT", "/transfers/")["body"]["errorInformation"]
    assert error["errorCode"] == "4001"


class TestYourOwnBankReceives:
    """Two banks outside pocketdpi, with the switch between them."""

    @pytest.fixture
    def transfer(self, pocketdpi, listener):
        pocketdpi.register_bank("mybank", listener.url)
        phone = "99911112222"
        pocketdpi.http.headers["date"] = "now"
        pocketdpi.switch("POST", f"/participants/MSISDN/{phone}", {"fspId": "mybank"},
                         source="mybank")  # fmt: skip
        listener.wait("PUT", f"/participants/MSISDN/{phone}")
        pocketdpi.switch("GET", f"/parties/MSISDN/{phone}")
        asked = listener.wait("GET", f"/parties/MSISDN/{phone}")
        assert asked["headers"]["fspiop-source"] == "testbank"
        info = {"partyIdType": "MSISDN", "partyIdentifier": phone, "fspId": "mybank"}
        pocketdpi.switch("PUT", f"/parties/MSISDN/{phone}", {"party": {"partyIdInfo": info}},
                         source="mybank", to="testbank")  # fmt: skip
        party = pocketdpi.wait_for("/parties/")["body"]["party"]

        request = pocketdpi.quote_body(party, "20")
        pocketdpi.switch("POST", "/quotes", request, to="mybank")
        listener.wait("POST", "/quotes")
        secret = b"s" * 32
        answer = {
            "transferAmount": request["amount"],
            "expiration": soon(),
            "ilpPacket": "AQAAAAAAAAA",
            "condition": condition_for(secret),
        }
        pocketdpi.switch("PUT", f"/quotes/{request['quoteId']}", answer, source="mybank",
                         to="testbank")  # fmt: skip
        quote = pocketdpi.wait_for("/quotes/")["body"]

        def send(seconds=30):
            body = pocketdpi.transfer_body(quote, "mybank", soon(seconds))
            pocketdpi.switch("POST", "/transfers", body, to="mybank")
            listener.wait("POST", "/transfers")
            return f"/transfers/{body['transferId']}", b64u(secret)

        return send

    def test_commit(self, pocketdpi, listener, transfer):
        path, fulfilment = transfer()
        assert position(pocketdpi, "testbank") == 20
        reply = pocketdpi.switch(
            "PUT", path, {"transferState": "RESERVED", "fulfilment": fulfilment}, source="mybank"
        )
        assert reply.status_code == 200
        assert pocketdpi.wait_for(path)["body"]["transferState"] == "COMMITTED"
        assert listener.wait("PATCH", path)["body"]["transferState"] == "COMMITTED"
        assert position(pocketdpi, "mybank") == -20

    def test_wrong_fulfilment(self, pocketdpi, transfer):
        path, _ = transfer()
        answer = {"transferState": "COMMITTED", "fulfilment": b64u(b"x" * 32)}
        assert pocketdpi.switch("PUT", path, answer, source="mybank").status_code == 400
        assert pocketdpi.wait_for(f"{path}/error")
        assert position(pocketdpi, "testbank") == 0

    def test_refusal(self, pocketdpi, transfer):
        path, _ = transfer()
        error = {"errorInformation": {"errorCode": "5104", "errorDescription": "No"}}
        pocketdpi.switch("PUT", f"{path}/error", error, source="mybank")
        assert pocketdpi.wait_for(f"{path}/error")["body"] == error
        assert position(pocketdpi, "testbank") == 0

    def test_timeout_gives_the_money_back(self, pocketdpi, transfer):
        path, fulfilment = transfer(seconds=1)
        callback = pocketdpi.wait_for(f"{path}/error")
        assert callback["body"]["errorInformation"]["errorCode"] == "3303"
        assert position(pocketdpi, "testbank") == 0
        late = {"transferState": "COMMITTED", "fulfilment": fulfilment}
        pocketdpi.switch("PUT", path, late, source="mybank")
        time.sleep(0.1)
        assert position(pocketdpi, "mybank") == 0

    def test_a_stranger_cannot_commit(self, pocketdpi, transfer):
        path, fulfilment = transfer()
        answer = {"transferState": "COMMITTED", "fulfilment": fulfilment}
        assert pocketdpi.switch("PUT", path, answer, source="greenwallet").status_code == 404


def test_unknown_transfer(pocketdpi):
    path = f"/transfers/{uuid.uuid4()}"
    pocketdpi.switch("GET", path)
    assert pocketdpi.wait_for(path)["body"]["errorInformation"]["errorCode"] == "3208"
