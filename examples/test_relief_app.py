"""How to test your own application with pocketdpi. Run it with: pytest examples

The pocketdpi fixture comes with the package. It is a running server with a
clean country, so each test starts from zero.
"""

import pytest
from relief_app import ReliefApp


@pytest.fixture
def app(pocketdpi):
    return ReliefApp(pocketdpi.url, "account:relief-fund@treasury")


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("Amina Diallo", "paid"),
        ("Joseph Banda", "no account"),
        ("Lucia Moreno", "refused"),
        ("Grace Wanjiru", "on its way"),
        ("Ibrahim Sesay", "not alive"),
    ],
)
def test_each_kind_of_person(app, pocketdpi, name, expected):
    assert app.pay(pocketdpi.person(name)["uin"], "50.00", "2026-06") == expected


def test_running_twice_pays_once(app, pocketdpi):
    uin = pocketdpi.person("Amina Diallo")["uin"]
    assert app.pay(uin, "50.00", "2026-06") == "paid"
    assert app.pay(uin, "50.00", "2026-06") == "already paid"
    assert len(pocketdpi.payments()) == 1


def test_a_whole_month(app, pocketdpi):
    heads = app.poor_heads(below=20)
    results = [app.pay(uin, "50.00", "2026-06") for uin in heads]
    assert results.count("paid") > 5
    assert len(pocketdpi.payments()) == results.count("paid") + results.count("on its way")


def test_the_payment_service_is_down(app, pocketdpi):
    uin = pocketdpi.person("Amina Diallo")["uin"]
    pocketdpi.fault("/disburse", status=503)
    with pytest.raises(Exception, match="503"):
        app.pay(uin, "50.00", "2026-06")
    assert app.pay(uin, "50.00", "2026-06") == "paid"
