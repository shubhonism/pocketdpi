import json
import re
import time
import uuid

import httpx
import jwt
import pytest

from pocketdpi.client import ASSERTION_TYPE
from pocketdpi.jose import JoseError, SigningKey, b64u, verify
from pocketdpi.server import running
from pocketdpi.state import Settings

BASE = "/v1/esignet"


@pytest.mark.parametrize("alg", ["PS256", "RS256", "ES256"])
def test_signatures_work_with_another_library(alg):
    key = SigningKey.generate(alg)
    token = key.sign({"sub": "me"})
    public = jwt.PyJWK(key.public_jwk)
    assert jwt.decode(token, public, algorithms=[alg]) == {"sub": "me"}
    theirs = jwt.encode({"sub": "you"}, jwt.PyJWK(key.private_jwk()).key, algorithm=alg)
    assert verify(theirs, key.public_jwk) == {"sub": "you"}
    again = SigningKey.from_jwk(json.loads(json.dumps(key.private_jwk())))
    assert verify(again.sign({"sub": "me"}), key.public_jwk) == {"sub": "me"}


def test_bad_signatures_are_refused():
    key, other = SigningKey.generate("ES256"), SigningKey.generate("ES256")
    token = key.sign({"sub": "me"})
    head, body, signature = token.split(".")
    forged = b64u(json.dumps({"sub": "boss"}).encode())
    none = b64u(json.dumps({"alg": "none"}).encode())
    for bad in (f"{head}.{forged}.{signature}", f"{none}.{body}.", "a.b.c", "", f"{head}.{body}"):
        with pytest.raises(JoseError):
            verify(bad, key.public_jwk)
    with pytest.raises(JoseError):
        verify(token, other.public_jwk)


class App:
    """A relying party with its own key, the way a real one would be."""

    def __init__(self, pocket, redirect_uris=("https://app.example.org/back",), **config):
        self.http, self.key = pocket.http, SigningKey.generate("RS256")
        self.id, self.redirect_uri = f"app-{uuid.uuid4().hex[:8]}", redirect_uris[0]
        request = {
            "clientId": self.id,
            "clientName": "App",
            "clientNameLangMap": {"eng": "App"},
            "relyingPartyId": self.id,
            "logoUri": "https://app.example.org/logo.png",
            "redirectUris": list(redirect_uris),
            "authContextRefs": ["mosip:idp:acr:generated-code"],
            "publicKey": self.key.public_jwk,
            "userClaims": ["name", "email", "birthdate"],
            "grantTypes": ["authorization_code"],
            "clientAuthMethods": ["private_key_jwt"],
            "additionalConfig": config,
        }
        body = {"requestTime": "2026-06-01T10:00:00.000Z", "request": request}
        self.created = self.http.post(f"{BASE}/client-mgmt/client", json=body).json()
        self.config = self.http.get(f"{BASE}/.well-known/openid-configuration").json()

    def assertion(self, endpoint="token_endpoint", **changes):
        issued = int(time.time())
        claims = {"iss": self.id, "sub": self.id, "aud": self.config[endpoint], "iat": issued,
                  "exp": issued + 60, "jti": uuid.uuid4().hex, **changes}  # fmt: skip
        return {
            "client_assertion_type": ASSERTION_TYPE,
            "client_assertion": self.key.sign({k: v for k, v in claims.items() if v is not None}),
        }

    def authorize(self, **changes):
        params = {"client_id": self.id, "redirect_uri": self.redirect_uri, "state": "s",
                  "response_type": "code", "scope": "openid profile email", **changes}  # fmt: skip
        return self.http.get(
            f"{BASE}/oauth2/authorize", params={k: v for k, v in params.items() if v is not None}
        )

    def code(self, uin, **changes):
        reply = self.authorize(pocket_login=uin, **changes)
        return httpx.URL(reply.headers["location"]).params["code"]

    def token(self, code, **changes):
        form = {"grant_type": "authorization_code", "code": code,
                "redirect_uri": self.redirect_uri, **self.assertion(), **changes}  # fmt: skip
        return self.http.post(f"{BASE}/oauth2/token", data=form)


def test_tokens_hold_up_to_a_strict_client(pocketdpi):
    app = App(pocketdpi)
    assert app.created["response"] == {"clientId": app.id, "status": "ACTIVE"}
    amina = pocketdpi.person("Amina Diallo")
    tokens = app.token(app.code(amina["uin"], nonce="n-1")).json()
    keys = jwt.PyJWKSet.from_dict(pocketdpi.http.get(f"{BASE}/oauth2/jwks").json())
    key = keys[jwt.get_unverified_header(tokens["id_token"])["kid"]]
    claims = jwt.decode(tokens["id_token"], key, algorithms=["PS256"], audience=app.id,
                        issuer=app.config["issuer"])  # fmt: skip
    assert claims["nonce"] == "n-1"
    assert claims["acr"] == "mosip:idp:acr:generated-code"

    bearer = {"authorization": f"Bearer {tokens['access_token']}"}
    reply = pocketdpi.http.get(f"{BASE}/oauth2/userinfo", headers=bearer)
    assert reply.headers["content-type"] == "application/jwt"
    info = jwt.decode(reply.text, key, algorithms=["PS256"], audience=app.id)
    assert info["sub"] == claims["sub"]
    assert info["name"] == "Amina Diallo"
    assert "gender" not in info  # asked for through the scope, but not registered
    assert amina["uin"] not in json.dumps([claims, info])


def test_two_apps_see_two_different_people(pocketdpi):
    uin = pocketdpi.person("Amina Diallo")["uin"]
    subjects = set()
    for app in (App(pocketdpi), App(pocketdpi)):
        for _ in range(2):
            token = app.token(app.code(uin)).json()["id_token"]
            subjects.add(jwt.decode(token, options={"verify_signature": False})["sub"])
    assert len(subjects) == 2


def test_a_code_works_once_and_only_for_its_client(pocketdpi):
    uin = pocketdpi.person("Amina Diallo")["uin"]
    app, thief = App(pocketdpi), App(pocketdpi)
    assert thief.token(app.code(uin)).json()["error"] == "invalid_grant"
    code = app.code(uin)
    assert app.token(code).status_code == 200
    assert app.token(code).json()["error"] == "invalid_grant"
    wrong = app.token(app.code(uin), redirect_uri="https://app.example.org/other")
    assert wrong.json()["error"] == "invalid_redirect_uri"


@pytest.mark.parametrize(
    "changes",
    [{"aud": "https://elsewhere.example.org"}, {"exp": 1}, {"jti": None}, {"iss": "someone"}],
)
def test_bad_client_assertions(pocketdpi, changes):
    app = App(pocketdpi)
    code = app.code(pocketdpi.person("Amina Diallo")["uin"])
    assert app.token(code, **app.assertion(**changes)).json()["error"] == "invalid_assertion"


def test_an_assertion_cannot_be_replayed(pocketdpi):
    app, uin = App(pocketdpi), pocketdpi.person("Amina Diallo")["uin"]
    assertion = app.assertion()
    assert app.token(app.code(uin), **assertion).status_code == 200
    assert app.token(app.code(uin), **assertion).json()["error"] == "invalid_assertion"


def test_pkce(pocketdpi):
    import hashlib

    app, uin = App(pocketdpi, require_pkce=True), pocketdpi.person("Amina Diallo")["uin"]
    assert app.authorize().status_code == 400
    challenge = b64u(hashlib.sha256(b"verifier").digest())
    pkce = {"code_challenge": challenge, "code_challenge_method": "S256"}
    assert app.token(app.code(uin, **pkce), code_verifier="guess").json()["error"] == "pkce_failed"
    assert app.token(app.code(uin, **pkce), code_verifier="verifier").status_code == 200


def test_pushed_requests(pocketdpi):
    app = App(pocketdpi, require_pushed_authorization_requests=True)
    uin = pocketdpi.person("Amina Diallo")["uin"]
    assert app.authorize().status_code == 400
    form = {"response_type": "code", "scope": "openid", "redirect_uri": app.redirect_uri,
            **app.assertion("pushed_authorization_request_endpoint")}  # fmt: skip
    pushed = pocketdpi.http.post(f"{BASE}/oauth2/par", data=form)
    assert pushed.status_code == 201
    params = {"client_id": app.id, "request_uri": pushed.json()["request_uri"]}
    url = f"{BASE}/oauth2/authorize"
    reply = pocketdpi.http.get(url, params={**params, "pocket_login": uin})
    assert reply.status_code == 302
    assert pocketdpi.http.get(url, params=params).status_code == 400  # used up


def test_redirects_only_go_where_they_may(pocketdpi):
    app = App(pocketdpi, redirect_uris=("https://app.example.org/*/back",))
    good, bad = "https://app.example.org/one/back", "https://app.example.org/one/two/back"
    assert app.authorize(redirect_uri=good).status_code == 200
    for uri in (bad, "https://evil.example.org/one/back", good + "/more", None):
        reply = app.authorize(redirect_uri=uri)
        assert (reply.status_code, "location" in reply.headers) == (400, False)
    assert app.authorize(client_id="<script>").status_code == 400


def test_pages_ask_for_consent(pocketdpi):
    app, amina = App(pocketdpi), pocketdpi.person("Amina Diallo")
    claims = json.dumps({"userinfo": {"name": {"essential": True}}})
    page = app.authorize(claims=claims).text
    key = re.search(r'name="transaction" value="([^"]+)"', page)[1]
    form = {"transaction": key, "uin": amina["uin"], "otp": "000000"}
    login = f"{BASE}/login"
    assert pocketdpi.http.post(login, data=form).status_code == 400
    # Nobody gets to the consent step without signing in first.
    skipped = {"transaction": key, "step": "consent", "choice": "allow"}
    assert pocketdpi.http.post(login, data=skipped).status_code == 400
    consent = pocketdpi.http.post(login, data={**form, "otp": "111111"}).text
    assert "Name (required)" in consent
    assert 'name="claim_email"' in consent
    answer = {**skipped, "claim_birthdate": "1"}  # email is left unticked
    back = pocketdpi.http.post(login, data=answer).headers["location"]
    assert httpx.URL(back).params["state"] == "s"
    token = app.token(httpx.URL(back).params["code"]).json()["access_token"]
    reply = pocketdpi.http.get(f"{BASE}/oauth2/userinfo",
                               headers={"authorization": f"Bearer {token}"})  # fmt: skip
    shared = jwt.decode(reply.text, options={"verify_signature": False})
    assert shared["birthdate"] == "1988-03-14"
    assert "email" not in shared

    page = app.authorize().text
    key = re.search(r'name="transaction" value="([^"]+)"', page)[1]
    pocketdpi.http.post(login, data={**form, "transaction": key, "otp": "111111"})
    denied = pocketdpi.http.post(
        login, data={"transaction": key, "step": "consent", "choice": "deny"}
    )
    assert httpx.URL(denied.headers["location"]).params["error"] == "consent_rejected"


def test_userinfo_needs_a_token(pocketdpi):
    assert pocketdpi.http.get(f"{BASE}/oauth2/userinfo").status_code == 401


def test_client_registration_errors(pocketdpi):
    url = f"{BASE}/client-mgmt/client"
    assert pocketdpi.http.post(url, json={}).json()["errors"][0]["errorCode"] == "invalid_input"
    bad_key = App(pocketdpi)
    request = {"clientId": "x", "clientName": "x", "relyingPartyId": "x", "userClaims": []}
    for changes, code in (
        ({}, "invalid_public_key"),
        ({"publicKey": bad_key.key.public_jwk, "userClaims": ["shoe_size"]}, "invalid_claim"),
        ({"clientId": bad_key.id}, "duplicate_client_id"),
    ):
        reply = pocketdpi.http.post(url, json={"request": {**request, **changes}}).json()
        assert reply["errors"][0]["errorCode"] == code


def test_the_helper_signs_in_with_the_old_algorithm_too():
    with running(Settings(signing_alg="RS256")) as pocket:
        session = pocket.sign_in(pocket.person("Amina Diallo")["uin"])
        assert jwt.get_unverified_header(session["id_token"])["alg"] == "RS256"
        with pytest.raises(PermissionError):
            pocket.sign_in(pocket.person("Ibrahim Sesay")["uin"])
