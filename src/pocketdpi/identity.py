"""Sign-in with a national ID, shaped like MOSIP eSignet 2.

OpenID Connect with the authorization code flow. Clients prove who they are
with a signed assertion (private_key_jwt), subjects are different for every
relying party, and userinfo comes back as a signed JWT.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from dataclasses import dataclass, field
from html import escape
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from .jose import JoseError, SigningKey, b64u, check_public_jwk, decode_unverified, verify
from .state import State, iso, read_strict_json
from .world import DISTRICTS, Person

BASE = "/v1/esignet"
OTP = "111111"
ACR = "mosip:idp:acr:generated-code"
ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
SCOPE_CLAIMS = {
    "profile": ("name", "given_name", "gender", "birthdate"),
    "email": ("email",),
    "phone": ("phone_number",),
}
CLAIMS = ("name", "given_name", "gender", "birthdate", "email", "phone_number", "address")
DEMO_CLIENT = "demo-client"


class AuthError(Exception):
    def __init__(self, code: str, description: str, status: int = 400):
        super().__init__(description)
        self.code, self.status = code, status

    def response(self) -> JSONResponse:
        body = {"error": self.code, "error_description": str(self)}
        return JSONResponse(body, self.status)


@dataclass
class Client:
    id: str
    name: str
    relying_party: str
    public_key: dict[str, Any]
    redirect_uris: list[str]
    claims: list[str]
    require_pkce: bool = False
    require_par: bool = False
    any_localhost: bool = False  # the demo client may return to any local port

    def allows(self, uri: str) -> bool:
        if self.any_localhost:
            try:
                parts = urlsplit(uri)
            except ValueError:
                return False
            if parts.scheme == "http" and parts.hostname in ("localhost", "127.0.0.1"):
                return True
        return any(_uri_matches(pattern, uri) for pattern in self.redirect_uris)


def _uri_matches(pattern: str, uri: str) -> bool:
    """* stands for one whole path part, ** for any number of them."""
    regex = re.escape(pattern).replace(r"/\*\*", "(/[^/?#]+)*").replace(r"/\*", "/[^/?#]+")
    return re.fullmatch(regex, uri) is not None


@dataclass
class Transaction:
    """One sign-in on its way through the login and consent pages."""

    client: Client
    params: dict[str, str]
    essential: list[str]
    voluntary: list[str]
    started: float = field(default_factory=time.time)
    person: Person | None = None
    signed_in_at: int = 0


@dataclass
class Grant:
    client: Client
    person: Person
    params: dict[str, str]
    claims: list[str]
    signed_in_at: int
    expires: float


def _form(body: bytes) -> dict[str, str]:
    return {name: values[0] for name, values in parse_qs(body.decode(errors="replace")).items()}


class Identity:
    def __init__(self, state: State):
        self.state = state
        self.key = SigningKey.generate(state.settings.signing_alg)
        self.demo_key = SigningKey.generate("RS256")
        state.on_reset(self._clear)

    def _clear(self) -> None:
        self.clients: dict[str, Client] = {
            DEMO_CLIENT: Client(
                id=DEMO_CLIENT,
                name="Demo benefits portal",
                relying_party="demo-relying-party",
                public_key=self.demo_key.public_jwk,
                redirect_uris=[],
                claims=list(CLAIMS),
                any_localhost=True,
            )
        }
        self._pushed: dict[str, tuple[dict[str, str], float]] = {}
        self._transactions: dict[str, Transaction] = {}
        self._codes: dict[str, Grant] = {}
        self._tokens: dict[str, Grant] = {}
        self._seen_assertions: set[tuple[str, str]] = set()

    @property
    def issuer(self) -> str:
        return self.state.settings.base_url + BASE

    # -- discovery --------------------------------------------------------------

    async def configuration(self, request: Request) -> Response:
        alg = self.state.settings.signing_alg
        return JSONResponse(
            {
                "issuer": self.issuer,
                "authorization_endpoint": f"{self.issuer}/oauth2/authorize",
                "token_endpoint": f"{self.issuer}/oauth2/token",
                "userinfo_endpoint": f"{self.issuer}/oauth2/userinfo",
                "jwks_uri": f"{self.issuer}/oauth2/jwks",
                "registration_endpoint": f"{self.issuer}/client-mgmt/client",
                "pushed_authorization_request_endpoint": f"{self.issuer}/oauth2/par",
                "require_pushed_authorization_requests": False,
                "scopes_supported": ["openid", *SCOPE_CLAIMS],
                "response_types_supported": ["code"],
                "response_modes_supported": ["query"],
                "grant_types_supported": ["authorization_code"],
                "subject_types_supported": ["pairwise"],
                "id_token_signing_alg_values_supported": [alg],
                "userinfo_signing_alg_values_supported": [alg],
                "token_endpoint_auth_methods_supported": ["private_key_jwt"],
                "token_endpoint_auth_signing_alg_values_supported": ["RS256", "PS256", "ES256"],
                "code_challenge_methods_supported": ["S256"],
                "acr_values_supported": [ACR],
                "claims_supported": list(CLAIMS),
                "claims_parameter_supported": True,
                "claim_types_supported": ["normal"],
                "display_values_supported": ["page"],
                "ui_locales_supported": ["en"],
            }
        )

    async def jwks(self, request: Request) -> Response:
        return JSONResponse({"keys": [self.key.public_jwk]})

    # -- clients ----------------------------------------------------------------

    async def create_client(self, request: Request) -> Response:
        """Register a relying party. The real service protects this call; here it is open."""

        def answer(response: Any, *errors: str) -> Response:
            listed = [{"errorCode": code, "errorMessage": code} for code in errors]
            return JSONResponse({"responseTime": iso(), "response": response, "errors": listed})

        try:
            body = read_strict_json(await request.body())
            spec = body["request"]
            client_id, name, party = spec["clientId"], spec["clientName"], spec["relyingPartyId"]
            redirect_uris, claims = spec.get("redirectUris") or [], spec["userClaims"]
            config = spec.get("additionalConfig") or {}
        except (ValueError, KeyError, TypeError, AttributeError):
            return answer(None, "invalid_input")
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 50:
            return answer(None, "invalid_client_id")
        if client_id in self.clients:
            return answer(None, "duplicate_client_id")
        try:
            check_public_jwk(spec.get("publicKey"))
        except JoseError:
            return answer(None, "invalid_public_key")
        if not isinstance(claims, list) or not set(claims) <= set(CLAIMS):
            return answer(None, "invalid_claim")
        if config.get("dpop_bound_access_tokens"):
            return answer(None, "invalid_additional_config")
        self.clients[client_id] = Client(
            id=client_id,
            name=str(name),
            relying_party=str(party),
            public_key=spec["publicKey"],
            redirect_uris=[str(uri) for uri in redirect_uris],
            claims=claims,
            require_pkce=bool(config.get("require_pkce")),
            require_par=bool(config.get("require_pushed_authorization_requests")),
        )
        return answer({"clientId": client_id, "status": "ACTIVE"})

    def _check_assertion(self, form: dict[str, str], audience: str) -> Client:
        """private_key_jwt: a short-lived token the client signs with its own key."""
        if form.get("client_assertion_type") != ASSERTION_TYPE:
            raise AuthError(
                "invalid_assertion_type", f"client_assertion_type must be {ASSERTION_TYPE}"
            )
        try:
            _, unverified = decode_unverified(form.get("client_assertion", ""))
            client = self.clients.get(str(unverified.get("sub")))
            if client is None:
                raise AuthError("invalid_client", "No client with that id", 401)
            claims = verify(form["client_assertion"], client.public_key)
        except JoseError as error:
            raise AuthError("invalid_assertion", str(error)) from None
        if claims.get("iss") != client.id:
            raise AuthError("invalid_assertion", "iss and sub must both be the client_id")
        audiences = claims.get("aud")
        if audience not in (audiences if isinstance(audiences, list) else [audiences]):
            raise AuthError("invalid_assertion", f"aud must be {audience}")
        if not isinstance(claims.get("exp"), (int, float)) or claims["exp"] < time.time():
            raise AuthError("invalid_assertion", "exp is missing or has passed")
        if not claims.get("iat") or not claims.get("jti"):
            raise AuthError("invalid_assertion", "iat and jti are required")
        if (client.id, str(claims["jti"])) in self._seen_assertions:
            raise AuthError("invalid_assertion", "This jti was already used")
        self._seen_assertions.add((client.id, str(claims["jti"])))
        return client

    # -- authorization ----------------------------------------------------------

    async def push(self, request: Request) -> Response:
        form = _form(await request.body())
        try:
            client = self._check_assertion(form, f"{self.issuer}/oauth2/par")
            params = {k: v for k, v in form.items() if not k.startswith("client_assertion")}
            params["client_id"] = client.id
            self._start(params)
        except AuthError as error:
            return error.response()
        request_uri = f"urn:ietf:params:oauth:request_uri:{secrets.token_urlsafe(24)}"
        self._pushed[request_uri] = (params, time.time() + 90)
        return JSONResponse({"request_uri": request_uri, "expires_in": 90}, 201)

    def _start(self, params: dict[str, str]) -> Transaction:
        client = self.clients.get(params.get("client_id", ""))
        if client is None:
            raise AuthError("invalid_client", "No client with that client_id")
        if not client.allows(params.get("redirect_uri", "")):
            raise AuthError(
                "invalid_redirect_uri", "redirect_uri is not registered for this client"
            )
        if params.get("response_type") != "code":
            raise AuthError("unsupported_response_type", "response_type must be code")
        scopes = params.get("scope", "").split()
        if "openid" not in scopes:
            raise AuthError("invalid_scope", "scope must include openid")
        if params.get("code_challenge") and params.get("code_challenge_method") != "S256":
            raise AuthError(
                "unsupported_pkce_challenge_method", "code_challenge_method must be S256"
            )
        if client.require_pkce and not params.get("code_challenge"):
            raise AuthError("invalid_request", "This client must send a code_challenge")
        essential: list[str] = []
        wanted = [claim for scope in scopes for claim in SCOPE_CLAIMS.get(scope, ())]
        if params.get("claims"):
            try:
                detail = read_strict_json(params["claims"]).get("userinfo") or {}
                wanted += list(detail)
                essential = [
                    k for k, v in detail.items() if isinstance(v, dict) and v.get("essential")
                ]
            except (ValueError, AttributeError):
                raise AuthError("invalid_request", "claims must be a JSON object") from None
        allowed = [claim for claim in dict.fromkeys(wanted) if claim in client.claims]
        return Transaction(
            client,
            params,
            essential=[claim for claim in allowed if claim in essential],
            voluntary=[claim for claim in allowed if claim not in essential],
        )

    async def authorize(self, request: Request) -> Response:
        params = dict(request.query_params)
        login_as = params.pop("pocket_login", None)
        try:
            if "request_uri" in params:
                pushed, expires = self._pushed.pop(params["request_uri"], ({}, 0.0))
                if expires < time.time() or pushed["client_id"] != params.get("client_id"):
                    raise AuthError("invalid_request_uri", "request_uri is unknown or has expired")
                params = pushed
            else:
                client = self.clients.get(params.get("client_id", ""))
                if client and client.require_par:
                    raise AuthError("invalid_request", "This client must use pushed requests")
            transaction = self._start(params)
        except AuthError as error:
            return HTMLResponse(
                _page("This sign-in can't start", f"<p>{escape(str(error))}</p>"), 400
            )
        if login_as:  # shortcut for scripts and tests: no pages, everything accepted
            transaction.person = self.state.world.people.get(login_as)
            if transaction.person is None or transaction.person.death_date:
                return self._go_back(transaction, error="access_denied")
            transaction.signed_in_at = int(time.time())
            return self._grant(transaction, transaction.essential + transaction.voluntary)
        key = secrets.token_urlsafe(24)
        self._transactions[key] = transaction
        return HTMLResponse(self._login_page(key, transaction))

    def _go_back(self, transaction: Transaction, **answer: str) -> Response:
        if "state" in transaction.params:
            answer["state"] = transaction.params["state"]
        uri = transaction.params["redirect_uri"]
        separator = "&" if urlsplit(uri).query else "?"
        return RedirectResponse(uri + separator + urlencode(answer), 302)

    def _grant(self, transaction: Transaction, claims: list[str]) -> Response:
        assert transaction.person is not None
        code = secrets.token_urlsafe(32)
        self._codes[code] = Grant(
            transaction.client,
            transaction.person,
            transaction.params,
            claims,
            transaction.signed_in_at,
            time.time() + 60,
        )
        return self._go_back(transaction, code=code)

    async def sign_in(self, request: Request) -> Response:
        """The login page posts here, and so does the consent page."""
        form = _form(await request.body())
        key = form.get("transaction", "")
        transaction = self._transactions.get(key)
        if transaction is None or transaction.started < time.time() - 600:
            text = "<p>This sign-in has expired. Go back to the app and start again.</p>"
            return HTMLResponse(_page("Expired", text), 400)
        if form.get("step") == "consent":
            if transaction.person is None:
                return HTMLResponse(self._login_page(key, transaction), 400)
            del self._transactions[key]
            if form.get("choice") != "allow":
                return self._go_back(transaction, error="consent_rejected")
            chosen = [claim for claim in transaction.voluntary if form.get(f"claim_{claim}")]
            return self._grant(transaction, transaction.essential + chosen)
        person = self.state.world.people.get(form.get("uin", "").strip())
        if person is None or person.death_date or form.get("otp") != OTP:
            problem = "That ID and code don't match. The code is always 111111 here."
            return HTMLResponse(self._login_page(key, transaction, problem), 400)
        transaction.person, transaction.signed_in_at = person, int(time.time())
        return HTMLResponse(self._consent_page(key, transaction))

    # -- tokens -----------------------------------------------------------------

    async def token(self, request: Request) -> Response:
        form = _form(await request.body())
        try:
            return JSONResponse(self._exchange(form), headers={"cache-control": "no-store"})
        except AuthError as error:
            return error.response()

    def _exchange(self, form: dict[str, str]) -> dict[str, Any]:
        if form.get("grant_type") != "authorization_code":
            raise AuthError("unsupported_grant_type", "grant_type must be authorization_code")
        client = self._check_assertion(form, f"{self.issuer}/oauth2/token")
        grant = self._codes.pop(form.get("code", ""), None)  # a code works once
        if grant is None or grant.client.id != client.id or grant.expires < time.time():
            raise AuthError("invalid_grant", "The code is unknown, used, or older than 60 seconds")
        if form.get("redirect_uri") != grant.params["redirect_uri"]:
            raise AuthError("invalid_redirect_uri", "redirect_uri differs from the first request")
        challenge = grant.params.get("code_challenge")
        if challenge:
            digest = b64u(hashlib.sha256(form.get("code_verifier", "").encode()).digest())
            if not secrets.compare_digest(digest, challenge):
                raise AuthError("pkce_failed", "code_verifier does not match code_challenge")
        issued = int(time.time())
        subject = self.subject(client, grant.person)
        shared = {"iss": self.issuer, "sub": subject, "iat": issued, "exp": issued + 3600}
        access_token = self.key.sign(
            {**shared, "aud": f"{self.issuer}/oauth2/userinfo", "client_id": client.id,
             "jti": secrets.token_urlsafe(12), "scope": grant.params["scope"]},
            typ="at+jwt",
        )  # fmt: skip
        half_hash = hashlib.sha256(access_token.encode()).digest()[:16]
        id_claims = {
            **shared,
            "aud": client.id,
            "auth_time": grant.signed_in_at,
            "acr": ACR,
            "at_hash": b64u(half_hash),
        }
        if "nonce" in grant.params:
            id_claims["nonce"] = grant.params["nonce"]
        grant.expires = issued + 3600
        self._tokens[access_token] = grant
        return {
            "token_type": "Bearer",
            "access_token": access_token,
            "id_token": self.key.sign(id_claims),
            "expires_in": 3600,
        }

    def subject(self, client: Client, person: Person) -> str:
        """Two relying parties can't tell that they serve the same person."""
        text = f"pocketdpi|{client.relying_party}|{person.uin}"
        return b64u(hashlib.sha256(text.encode()).digest())

    async def userinfo(self, request: Request) -> Response:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        grant = self._tokens.get(token.strip())
        if scheme.lower() != "bearer" or grant is None or grant.expires < time.time():
            challenge = {"www-authenticate": 'Bearer error="invalid_token"'}
            return Response(status_code=401, headers=challenge)
        person = grant.person
        everything = {
            "name": person.name,
            "given_name": person.given_name,
            "gender": person.sex,
            "birthdate": person.birth_date.isoformat(),
            "email": person.email,
            "phone_number": person.phone,
            "address": {"region": DISTRICTS[person.district]},
        }
        claims: dict[str, Any] = {name: everything[name] for name in grant.claims}
        issued = int(time.time())
        claims.update(
            iss=self.issuer, sub=self.subject(grant.client, person), aud=grant.client.id, iat=issued
        )
        return Response(self.key.sign(claims), media_type="application/jwt")

    # -- pages ------------------------------------------------------------------

    def _login_page(self, key: str, transaction: Transaction, problem: str = "") -> str:
        people = [p for p in self.state.world.test_people() if not p.death_date]
        options = "".join(
            f'<option value="{p.uin}">{escape(p.name)}: {escape(p.test_case or "")}</option>'
            for p in people
        )
        alert = f'<p role="alert" class="alert">{escape(problem)}</p>' if problem else ""
        return _page(
            f"Sign in to {transaction.client.name}",
            f"""{alert}
            <form method="post" action="{BASE}/login">
              <input type="hidden" name="transaction" value="{escape(key)}">
              <label for="uin">National ID</label>
              <input id="uin" name="uin" list="people" value="{people[0].uin}"
                     inputmode="numeric" autocomplete="off" required>
              <datalist id="people">{options}</datalist>
              <label for="otp">One-time code</label>
              <input id="otp" name="otp" value="{OTP}"
                     inputmode="numeric" autocomplete="off" required>
              <button>Continue</button>
            </form>
            <p class="hint">Everyone here is made up, and the code is always {OTP}.</p>""",
        )

    def _consent_page(self, key: str, transaction: Transaction) -> str:
        def label(claim: str) -> str:
            return claim.replace("_", " ").capitalize()

        fixed = "".join(f"<li>{label(claim)} (required)</li>" for claim in transaction.essential)
        boxes = "".join(
            f'<label class="check"><input type="checkbox" name="claim_{claim}" value="1" checked> '
            f"{label(claim)}</label>"
            for claim in transaction.voluntary
        )
        assert transaction.person is not None
        return _page(
            f"Share your details with {transaction.client.name}?",
            f"""<p>Signed in as {escape(transaction.person.name)}.</p>
            <form method="post" action="{BASE}/login">
              <input type="hidden" name="transaction" value="{escape(key)}">
              <input type="hidden" name="step" value="consent">
              <ul>{fixed}</ul>{boxes}
              <button name="choice" value="allow">Share</button>
              <button name="choice" value="deny" class="plain">Don't share</button>
            </form>""",
        )

    def routes(self) -> list[Route]:
        return [
            Route(f"{BASE}/.well-known/openid-configuration", self.configuration),
            Route(f"{BASE}/.well-known/jwks.json", self.jwks),
            Route(f"{BASE}/oauth2/jwks", self.jwks),
            Route(f"{BASE}/client-mgmt/client", self.create_client, methods=["POST"]),
            Route(f"{BASE}/oauth2/par", self.push, methods=["POST"]),
            Route(f"{BASE}/oauth2/authorize", self.authorize),
            Route(f"{BASE}/login", self.sign_in, methods=["POST"]),
            Route(f"{BASE}/oauth2/token", self.token, methods=["POST"]),
            Route(f"{BASE}/oauth2/userinfo", self.userinfo),
        ]


def _page(title: str, content: str) -> str:
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)}</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ font: 16px/1.5 system-ui, sans-serif;
    max-width: 26rem; margin: 12vh auto; padding: 0 1rem; }}
  h1 {{ font-size: 1.4rem; line-height: 1.25; }}
  label {{ display: block; margin: 1rem 0 .25rem; font-weight: 600; }}
  label.check {{ font-weight: 400; margin: .4rem 0; }}
  input:not([type=checkbox]) {{ width: 100%; box-sizing: border-box; font: inherit; padding: .6rem;
    border: 1px solid GrayText; border-radius: 6px; }}
  button {{ font: inherit; font-weight: 600; margin: 1.25rem .5rem 0 0; padding: .6rem 1.2rem;
    border: 1px solid #0b6b57; border-radius: 6px; background: #0b6b57; color: #fff; }}
  button.plain {{ background: none; color: inherit; border-color: GrayText; }}
  .hint {{ opacity: .75; font-size: .9rem; }}
  .alert {{ border-left: 4px solid #b3261e; padding-left: .75rem; }}
</style></head>
<body><h1>{escape(title)}</h1>{content}</body></html>"""
