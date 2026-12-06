import time
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from joserfc import jwk, jwt
import pytest

from repokiln_app.auth import Authentication
from repokiln_app.db import BrowserSession


def test_machine_tokens_enforce_issuer_audience_signature_expiry(settings, factory):
    settings.oidc_audience = "repokiln-api"
    auth = Authentication(settings, factory)
    key = jwk.RSAKey.generate_key(2048, parameters={"kid": "test-key"})
    auth.jwks = {"keys": [key.as_dict(private=False)]}
    auth.jwks_time = time.monotonic()
    claims = {
        "iss": settings.oidc_issuer,
        "aud": settings.oidc_audience,
        "exp": int(time.time()) + 60,
        "sub": "machine",
        "groups": ["ops"],
    }
    encoded = lambda c: jwt.encode({"alg": "RS256", "kid": "test-key"}, c, key)
    assert auth.bearer(encoded(claims)).allows("debian-13", trigger=True)
    for mutation in (
        {"iss": "https://attacker.example.com"},
        {"aud": settings.oidc_client_id},
        {"exp": int(time.time()) - 60},
        {"groups": ["unauthorized"]},
    ):
        auth.jwks_time = time.monotonic()
        with pytest.raises(HTTPException):
            auth.bearer(encoded({**claims, **mutation}))
    other = jwk.RSAKey.generate_key(2048, parameters={"kid": "test-key"})
    auth.jwks_time = time.monotonic()
    with pytest.raises(HTTPException):
        auth.bearer(jwt.encode({"alg": "RS256", "kid": "test-key"}, claims, other))
    settings.oidc_audience = ""


def test_oidc_callback_persists_only_opaque_session(settings, factory):
    import asyncio

    auth = Authentication(settings, factory)
    request = Mock()
    request.session = {"state": "test"}
    token = {
        "access_token": "never-store-this",
        "refresh_token": "nor-this",
        "userinfo": {
            "iss": settings.oidc_issuer,
            "sub": "user-123",
            "name": "Operator",
            "groups": ["ops"],
        },
    }
    with patch.object(
        auth.oauth.idp, "authorize_access_token", new=AsyncMock(return_value=token)
    ):
        response = asyncio.run(auth.callback(request))
    assert response.status_code == 303
    cookie = response.headers["set-cookie"]
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    assert "never-store-this" not in cookie
    with factory() as db:
        from sqlalchemy import select

        session = db.scalar(select(BrowserSession))
        assert session.subject.endswith("|user-123")
        assert len(session.digest) == 64
        assert "never-store-this" not in str(session.__dict__)
    assert request.session == {}


def test_oidc_callback_rejects_unassigned_identity(settings, factory):
    import asyncio

    auth = Authentication(settings, factory)
    request = Mock()
    request.session = {}
    with patch.object(
        auth.oauth.idp,
        "authorize_access_token",
        new=AsyncMock(
            return_value={
                "userinfo": {"iss": settings.oidc_issuer, "sub": "user", "groups": []}
            }
        ),
    ):
        with pytest.raises(HTTPException):
            asyncio.run(auth.callback(request))
