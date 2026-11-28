import sys
import types
from types import SimpleNamespace

from apps.api import auth


def test_validate_cognito_id_token_uses_pyjwt_pyjwk(monkeypatch) -> None:
    calls: dict[str, object] = {}

    class _PyJWK:
        @classmethod
        def from_dict(cls, value):
            calls["jwk"] = value
            return SimpleNamespace(key="cognito-public-key")

    fake_jwt = types.ModuleType("jwt")
    fake_jwt.InvalidTokenError = type("InvalidTokenError", (Exception,), {})
    fake_jwt.PyJWK = _PyJWK
    fake_jwt.get_unverified_header = lambda token: {"alg": "RS256", "kid": "key-1"}

    def decode(token, *, key, algorithms, audience, issuer, options):
        calls["decode"] = {
            "token": token,
            "key": key,
            "algorithms": algorithms,
            "audience": audience,
            "issuer": issuer,
            "options": options,
        }
        return {
            "sub": "subject-1",
            "cognito:username": "thomas.karld@gmail.com",
            "email": "thomas.karld@gmail.com",
            "token_use": "id",
        }

    fake_jwt.decode = decode
    monkeypatch.setitem(sys.modules, "jwt", fake_jwt)
    monkeypatch.setenv("HORIZON_COGNITO_USER_POOL_ID", "us-east-1_pool")
    monkeypatch.setenv("HORIZON_COGNITO_CLIENT_ID", "client-1")
    monkeypatch.setenv("HORIZON_COGNITO_ISSUER", "https://issuer.example")
    monkeypatch.setattr(
        auth,
        "_fetch_jwks",
        lambda issuer: {"keys": [{"kid": "key-1", "kty": "RSA", "n": "n", "e": "AQAB"}]},
    )

    principal = auth.validate_cognito_id_token("id-token")

    assert principal.username == "thomas.karld@gmail.com"
    assert calls["jwk"] == {"kid": "key-1", "kty": "RSA", "n": "n", "e": "AQAB"}
    assert calls["decode"]["key"] == "cognito-public-key"
