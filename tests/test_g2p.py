import time
from decimal import Decimal

import pytest

TREASURY = "account:relief-fund@treasury"


def order(fa, amount="50.00", reference="r1", **more):
    return {
        "reference_id": reference,
        "payer_fa": TREASURY,
        "payee_fa": fa,
        "amount": amount,
        **more,
    }


def pay(pocket, *orders):
    reply = pocket.call("/disburse/sync/disburse", "disburse", {"disbursements": list(orders)})
    return reply["message"]["disbursements_status"]


def test_resolve(pocketdpi):
    amina, joseph = pocketdpi.person("Amina Diallo"), pocketdpi.person("Joseph Banda")
    assert pocketdpi.resolve(amina["uin"])["fa"] == amina["account"]
    assert pocketdpi.resolve(joseph["uin"])["status_reason_code"] == "succ.id.not_found"
    assert pocketdpi.resolve("9999999999")["status_reason_code"] == "rjct.id.invalid"


def test_link_update_unlink(pocketdpi):
    joseph, amina = pocketdpi.person("Joseph Banda"), pocketdpi.person("Amina Diallo")

    def change(verb, **fields):
        entry = {"reference_id": "1", "timestamp": "2026-06-01T10:00:00Z", **fields}
        reply = pocketdpi.call(f"/mapper/sync/{verb}", verb, {f"{verb}_request": [entry]})
        return reply["message"][f"{verb}_response"][0]

    person = {"id": f"uin:{joseph['uin']}@nid"}
    assert change("link", **person, fa="account:1@nowhere")["status"] == "rjct"
    assert change("link", **person, fa=amina["account"])["status"] == "succ"
    assert change("link", **person, fa=amina["account"])["status"] == "rjct"
    assert change("update", **person, fa="account:100003@bluebank")["status"] == "succ"
    assert pocketdpi.resolve(joseph["uin"])["fa"] == "account:100003@bluebank"
    assert change("unlink", **person)["status"] == "succ"
    assert change("unlink", **person)["status"] == "rjct"


def test_payment_moves_money_once(pocketdpi):
    fa = pocketdpi.person("Amina Diallo")["account"]
    assert pay(pocketdpi, order(fa))[0]["status"] == "succ"
    again = pay(pocketdpi, order(fa))[0]
    assert again["status_reason_code"] == "rjct.reference_id.duplicate"
    assert Decimal(pocketdpi.person("Amina Diallo")["balance"]) == 50
    assert pocketdpi.disbursement_status("r1")["status"] == "succ"
    assert pocketdpi.disbursement_status("r2") is None


@pytest.mark.parametrize(
    ("who", "changes", "code"),
    [
        ("Lucia Moreno", {}, "rjct.payee_fa.invalid"),
        ("Tomas Reyes", {"amount": "100.01"}, "rjct.amount.invalid"),
        ("Amina Diallo", {"amount": "50"}, "rjct.amount.invalid"),
        ("Amina Diallo", {"amount": 50.0}, "rjct.amount.invalid"),
        ("Amina Diallo", {"amount": "-5.00"}, "rjct.amount.invalid"),
        ("Amina Diallo", {"amount": "9000000.00"}, "rjct.payer_fa.invalid"),
        ("Amina Diallo", {"payer_fa": "account:100003@bluebank"}, "rjct.payer_fa.invalid"),
        ("Amina Diallo", {"payee_fa": "somewhere"}, "rjct.payee_fa.invalid"),
        ("Amina Diallo", {"currency_code": "XAF"}, "rjct.currency_code.invalid"),
        ("Amina Diallo", {"scheduled_timestamp": "2001-01-01T00:00:00Z"},
         "rjct.schedule_ts.invalid"),
    ],
)  # fmt: skip
def test_refused_payments_move_nothing(pocketdpi, who, changes, code):
    result = pay(pocketdpi, {**order(pocketdpi.person(who)["account"]), **changes})[0]
    assert (result["status"], result["status_reason_code"]) == ("rjct", code)
    assert pocketdpi.payments() == []


def test_slow_payment_is_pending_first(pocketdpi):
    grace = pocketdpi.person("Grace Wanjiru")
    assert pay(pocketdpi, order(grace["account"]))[0]["status"] == "pdng"
    assert pocketdpi.person("Grace Wanjiru")["balance"] == "0"
    deadline = time.monotonic() + 5
    while pocketdpi.disbursement_status("r1")["status"] == "pdng":
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert Decimal(pocketdpi.person("Grace Wanjiru")["balance"]) == 50


def test_batch_callback_waits_for_the_slowest(pocketdpi, listener):
    accounts = [pocketdpi.person(n)["account"] for n in ("Amina Diallo", "Grace Wanjiru")]
    orders = [order(fa, reference=f"r{n}") for n, fa in enumerate(accounts)]
    started = time.monotonic()
    pocketdpi.call("/disburse", "disburse", {"disbursements": orders}, listener.url)
    callback = listener.wait("POST", "/on-disburse")["body"]
    assert time.monotonic() - started > 1.9
    assert [e["status"] for e in callback["message"]["disbursements_status"]] == ["succ"] * 2
    assert callback["header"]["total_count"] == 2


def test_lost_callback(pocketdpi, listener):
    daniel = pocketdpi.person("Daniel Fofana")
    pocketdpi.call("/disburse", "disburse", {"disbursements": [order(daniel["account"])]},
                   listener.url)  # fmt: skip
    time.sleep(0.3)
    assert listener.received == []
    assert pocketdpi.disbursement_status("r1")["status"] == "succ"


def test_faults(pocketdpi):
    pocketdpi.fault("/mapper", status=503, times=1)
    path = "/mapper/sync/resolve"
    assert pocketdpi.http.post(path, json={}).status_code == 503
    assert pocketdpi.http.post(path, json={}).status_code == 400
    pocketdpi.fault("/mapper", delay_ms=300)
    started = time.monotonic()
    pocketdpi.http.post(path, json={})
    assert time.monotonic() - started >= 0.3
