"""The small part of JOSE that pocketdpi needs: JWKs and compact JWS.

Only signing and verifying, only asymmetric keys, and the algorithm is always
fixed by the caller. Nothing here accepts "alg": "none" or a shared secret.
"""

from __future__ import annotations

import base64
import hashlib
import json
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import (
    decode_dss_signature,
    encode_dss_signature,
)

ALGORITHMS = ("PS256", "RS256", "ES256")


class JoseError(ValueError):
    """A key or token could not be read, or its signature is wrong."""


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(text: str) -> bytes:
    try:
        return base64.b64decode(text + "=" * (-len(text) % 4), altchars=b"-_", validate=True)
    except ValueError as exc:
        raise JoseError("not base64url") from exc


def _uint(value: int, length: int | None = None) -> str:
    return b64u(value.to_bytes(length or (value.bit_length() + 7) // 8, "big"))


def _to_int(text: str) -> int:
    return int.from_bytes(b64u_decode(text), "big")


def thumbprint(jwk: dict[str, Any]) -> str:
    """RFC 7638 thumbprint, used as the key id."""
    fields = {"RSA": ("e", "kty", "n"), "EC": ("crv", "kty", "x", "y")}[jwk["kty"]]
    canonical = json.dumps({name: jwk[name] for name in fields}, separators=(",", ":"))
    return b64u(hashlib.sha256(canonical.encode()).digest())


class SigningKey:
    """A private key with its public JWK."""

    def __init__(self, private_key: rsa.RSAPrivateKey | ec.EllipticCurvePrivateKey, alg: str):
        if alg not in ALGORITHMS:
            raise JoseError(f"unsupported algorithm {alg}")
        self._key = private_key
        self.alg = alg
        self.public_jwk = self._public_jwk()
        self.kid = self.public_jwk["kid"]

    @classmethod
    def generate(cls, alg: str = "PS256") -> SigningKey:
        if alg == "ES256":
            return cls(ec.generate_private_key(ec.SECP256R1()), alg)
        return cls(rsa.generate_private_key(public_exponent=65537, key_size=2048), alg)

    @classmethod
    def from_jwk(cls, jwk: dict[str, Any]) -> SigningKey:
        try:
            if jwk["kty"] == "RSA":
                public = rsa.RSAPublicNumbers(_to_int(jwk["e"]), _to_int(jwk["n"]))
                p, q, d = (_to_int(jwk[name]) for name in ("p", "q", "d"))
                key: Any = rsa.RSAPrivateNumbers(
                    p, q, d, d % (p - 1), d % (q - 1), rsa.rsa_crt_iqmp(p, q), public
                ).private_key()
                return cls(key, jwk.get("alg", "PS256"))
            numbers = ec.EllipticCurvePublicNumbers(
                _to_int(jwk["x"]), _to_int(jwk["y"]), ec.SECP256R1()
            )
            key = ec.EllipticCurvePrivateNumbers(_to_int(jwk["d"]), numbers).private_key()
            return cls(key, "ES256")
        except (KeyError, ValueError, TypeError) as exc:
            raise JoseError("not a usable private JWK") from exc

    def _public_jwk(self) -> dict[str, Any]:
        numbers = self._key.public_key().public_numbers()
        jwk: dict[str, Any]
        if isinstance(numbers, rsa.RSAPublicNumbers):
            jwk = {"kty": "RSA", "n": _uint(numbers.n), "e": _uint(numbers.e)}
        else:
            jwk = {
                "kty": "EC",
                "crv": "P-256",
                "x": _uint(numbers.x, 32),
                "y": _uint(numbers.y, 32),
            }
        return {**jwk, "kid": thumbprint(jwk), "use": "sig", "alg": self.alg}

    def private_jwk(self) -> dict[str, Any]:
        numbers = self._key.private_numbers()
        if isinstance(numbers, rsa.RSAPrivateNumbers):
            secret = {
                "d": _uint(numbers.d),
                "p": _uint(numbers.p),
                "q": _uint(numbers.q),
                "dp": _uint(numbers.dmp1),
                "dq": _uint(numbers.dmq1),
                "qi": _uint(numbers.iqmp),
            }
        else:
            secret = {"d": _uint(numbers.private_value, 32)}
        return {**self.public_jwk, **secret}

    def sign(self, claims: dict[str, Any], **header: Any) -> str:
        head = {"alg": self.alg, "kid": self.kid, "typ": "JWT", **header}
        signing_input = ".".join(
            b64u(json.dumps(part, separators=(",", ":")).encode()) for part in (head, claims)
        )
        data = signing_input.encode()
        if isinstance(self._key, rsa.RSAPrivateKey):
            signature = self._key.sign(data, _padding(self.alg), hashes.SHA256())
        else:
            r, s = decode_dss_signature(self._key.sign(data, ec.ECDSA(hashes.SHA256())))
            signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return f"{signing_input}.{b64u(signature)}"


def _padding(alg: str) -> Any:
    if alg == "PS256":
        return padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256.digest_size)
    return padding.PKCS1v15()


def _public_key(jwk: dict[str, Any]) -> Any:
    try:
        if jwk["kty"] == "RSA":
            return rsa.RSAPublicNumbers(_to_int(jwk["e"]), _to_int(jwk["n"])).public_key()
        if jwk["kty"] == "EC" and jwk.get("crv") == "P-256":
            return ec.EllipticCurvePublicNumbers(
                _to_int(jwk["x"]), _to_int(jwk["y"]), ec.SECP256R1()
            ).public_key()
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise JoseError("not a usable public JWK") from exc
    raise JoseError("only RSA and EC P-256 keys are supported")


def check_public_jwk(jwk: Any) -> None:
    """Raise JoseError unless this is a public key that verify() can use."""
    if not isinstance(jwk, dict):
        raise JoseError("the public key must be a JWK object")
    _public_key(jwk)


def decode_unverified(token: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Header and claims, with no signature check. Use only to pick a key."""
    parts = token.split(".")
    if len(parts) != 3:
        raise JoseError("not a compact JWS")
    try:
        header, claims = (json.loads(b64u_decode(part)) for part in parts[:2])
    except ValueError as exc:
        raise JoseError("not a compact JWS") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise JoseError("not a compact JWS")
    return header, claims


def verify(token: str, jwk: dict[str, Any], algorithms: tuple[str, ...] = ALGORITHMS) -> dict:
    """Check the signature and return the claims. Times are the caller's job."""
    header, claims = decode_unverified(token)
    alg = header.get("alg")
    if alg not in algorithms:
        raise JoseError(f"algorithm {alg!r} is not accepted here")
    key = _public_key(jwk)
    signing_input, _, signature_text = token.rpartition(".")
    signature, data = b64u_decode(signature_text), signing_input.encode()
    try:
        if isinstance(key, rsa.RSAPublicKey) and alg in ("PS256", "RS256"):
            key.verify(signature, data, _padding(alg), hashes.SHA256())
        elif isinstance(key, ec.EllipticCurvePublicKey) and alg == "ES256" and len(signature) == 64:
            r, s = (int.from_bytes(half, "big") for half in (signature[:32], signature[32:]))
            key.verify(encode_dss_signature(r, s), data, ec.ECDSA(hashes.SHA256()))
        else:
            raise JoseError("the key does not fit the algorithm")
    except InvalidSignature as exc:
        raise JoseError("the signature is wrong") from exc
    return claims
