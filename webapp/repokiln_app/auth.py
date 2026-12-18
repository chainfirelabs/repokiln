import base64
import hashlib
import json
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import timedelta

import httpx
from authlib.integrations.starlette_client import OAuth
from fastapi import HTTPException, Request
from fastapi.responses import RedirectResponse
from joserfc import jwk, jwt

from .db import Audit, BrowserSession, User, now


@dataclass
class Identity:
    subject: str
    name: str
    groups: list[str]
    bindings: dict
    csrf: str | None = None
    auth_method: str = "oidc"
    must_change_password: bool = False
    # True only for a signed-in browser session: bearer tokens cannot manage keys.
    interactive: bool = False

    def permissions(self, repository_key=None):
        roles = set()
        for group in self.groups:
            rule = self.bindings.get(group, {})
            scopes = rule.get("repositories", [])
            if scopes and (
                repository_key is None or "*" in scopes or repository_key in scopes
            ):
                roles.add(rule["role"])
        return roles

    def allows(self, key, *, trigger=False):
        roles = self.permissions(key)
        return bool(roles & {"operator", "administrator"}) if trigger else bool(roles)

    def can_publish(self, key):
        return bool(self.permissions(key) & {"publisher", "administrator"})

    def can_manage_credentials(self, key):
        return "administrator" in self.permissions(key)


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


class Authentication:
    def __init__(self, settings, sessions):
        self.settings, self.sessions = settings, sessions
        self.oauth = OAuth()
        if settings.oidc_enabled:
            self.oauth.register(
                "idp",
                client_id=settings.oidc_client_id,
                client_secret=settings.oidc_client_secret,
                server_metadata_url=settings.oidc_issuer.rstrip("/")
                + "/.well-known/openid-configuration",
                client_kwargs={
                    "scope": "openid profile groups",
                    "code_challenge_method": "S256",
                },
            )
        self.jwks = None
        self.jwks_time = 0
        self.jwks_attempt = None
        self.jwks_lock = threading.Lock()

    async def login(self, request):
        if not self.settings.oidc_enabled:
            raise HTTPException(404, "OIDC login disabled")
        return await self.oauth.idp.authorize_redirect(
            request, self.settings.public_url + "/auth/callback"
        )

    async def callback(self, request):
        if not self.settings.oidc_enabled:
            raise HTTPException(404, "OIDC login disabled")
        try:
            token = await self.oauth.idp.authorize_access_token(request)
            claims = token.get("userinfo")
            if (
                not claims
                or claims.get("iss") != self.settings.oidc_issuer
                or not claims.get("sub")
            ):
                raise ValueError("Invalid identity")
            identity = self.identity(claims)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(401, "OIDC authentication failed") from None
        with self.sessions.begin() as db:
            from sqlalchemy.dialects.postgresql import insert

            db.execute(
                insert(User)
                .values(
                    issuer=claims["iss"],
                    subject=claims["sub"],
                    name=identity.name,
                    last_login=now(),
                )
                .on_conflict_do_update(
                    index_elements=["issuer", "subject"],
                    set_={"name": identity.name, "last_login": now()},
                )
            )
            secret = self.new_session(db, identity)
            db.add(Audit(actor=identity.subject, action="login", result="succeeded"))
        request.session.clear()  # Provider tokens never enter the browser session.
        response = RedirectResponse("/", status_code=303)
        self.session_cookie(response, secret)
        return response

    def new_session(self, db, identity):
        secret, csrf = secrets.token_urlsafe(48), secrets.token_urlsafe(32)
        db.add(
            BrowserSession(
                digest=digest(secret),
                subject=identity.subject,
                name=identity.name,
                groups=identity.groups,
                csrf=csrf,
                expires_at=now() + timedelta(seconds=self.settings.session_seconds),
            )
        )
        return secret

    def session_cookie(self, response, secret):
        response.set_cookie(
            "__Host-repokiln",
            secret,
            secure=True,
            httponly=True,
            samesite="lax",
            path="/",
            max_age=self.settings.session_seconds,
        )

    def identity(self, claims):
        groups = claims.get("groups", [])
        if not isinstance(groups, list) or not all(
            isinstance(group, str) for group in groups
        ):
            raise HTTPException(403, "Invalid group claims")
        user = Identity(
            self.settings.oidc_issuer + "|" + claims["sub"],
            str(claims.get("name", claims["sub"]))[:200],
            groups,
            self.settings.role_bindings,
        )
        if not user.permissions():
            raise HTTPException(403, "No application role assigned")
        return user

    def bearer(self, token):
        from .api_keys import PREFIX

        if token.startswith(PREFIX):
            from .api_keys import authenticate

            return authenticate(self.sessions, self.settings, token)
        if token.startswith("rpk_"):
            from .credentials import check
            from .db import Repository

            try:
                identifier, secret = token[4:].split(".", 1)
                with self.sessions() as db:
                    credential = check(db, identifier, secret, "publish")
                    if not credential:
                        raise ValueError()
                    keys = [
                        db.get(Repository, value).key
                        for value in credential.repositories
                        if db.get(Repository, value)
                        and not db.get(Repository, value).archived
                    ]
                return Identity(
                    "credential:" + identifier,
                    "CI publisher",
                    ["__publisher__"],
                    {"__publisher__": {"role": "publisher", "repositories": keys}},
                )
            except Exception:
                raise HTTPException(401, "Invalid publisher credential") from None
        if not self.settings.oidc_enabled or not self.settings.oidc_audience:
            raise HTTPException(401, "Machine-token authentication is not configured")
        try:
            if len(token) > 16384 or token.count(".") != 2:
                raise ValueError("Invalid access-token format")
            header = json.loads(base64.urlsafe_b64decode(token.split(".", 1)[0] + "=="))
            if not isinstance(header, dict) or header.get("alg") not in (
                "RS256",
                "PS256",
                "ES256",
            ):
                raise ValueError("Unsupported signing algorithm")
            kid = header.get("kid")
            if kid is not None and (not isinstance(kid, str) or len(kid) > 128):
                raise ValueError("Invalid signing-key identifier")
            if self.jwks is None or time.monotonic() - self.jwks_time > 300:
                self.refresh_keys()
            if (
                isinstance(kid, str)
                and kid
                and not any(key.get("kid") == kid for key in self.jwks.get("keys", []))
            ):
                self.refresh_keys(force=True)
            token_value = jwt.decode(
                token,
                jwk.KeySet.import_key_set(self.jwks),
                algorithms=["RS256", "PS256", "ES256"],
            )
            claims = token_value.claims
            jwt.JWTClaimsRegistry(
                leeway=30,
                iss={"essential": True, "value": self.settings.oidc_issuer},
                aud={"essential": True, "value": self.settings.oidc_audience},
                exp={"essential": True},
                sub={"essential": True},
            ).validate(claims)
            if self.settings.oidc_audience == self.settings.oidc_client_id:
                raise ValueError("API audience must differ from OIDC client ID")
            return self.identity(claims)
        except HTTPException:
            raise
        except Exception:
            # Invalid claims/signatures must not invalidate the shared cache.
            raise HTTPException(401, "Invalid access token") from None

    def refresh_keys(self, force=False):
        if not self.jwks_lock.acquire(blocking=False):
            raise ValueError("Signing-key refresh already in progress")
        try:
            timestamp = time.monotonic()
            if (
                not force
                and self.jwks is not None
                and timestamp - self.jwks_time <= 300
            ):
                return
            if self.jwks_attempt is not None and timestamp - self.jwks_attempt < 30:
                raise ValueError("Signing-key refresh temporarily limited")
            self.jwks_attempt = timestamp
            with httpx.Client(timeout=10, follow_redirects=False) as client:
                metadata = client.get(
                    self.settings.oidc_issuer.rstrip("/")
                    + "/.well-known/openid-configuration"
                )
                metadata.raise_for_status()
                info = metadata.json()
                if info.get("issuer") != self.settings.oidc_issuer or not info[
                    "jwks_uri"
                ].startswith("https://"):
                    raise ValueError("Unexpected discovery metadata")
                result = client.get(info["jwks_uri"])
                result.raise_for_status()
                self.jwks = result.json()
                self.jwks_time = time.monotonic()
        finally:
            self.jwks_lock.release()

    def current(self, request: Request):
        authorization = request.headers.get("authorization", "")
        if authorization:
            scheme, _, token = authorization.partition(" ")
            if scheme.lower() != "bearer" or not token:
                raise HTTPException(401, "Bearer token required")
            return self.bearer(token)
        secret = request.cookies.get("__Host-repokiln", "")
        if secret:
            with self.sessions() as db:
                session = db.get(BrowserSession, digest(secret))
                if session and session.expires_at > now():
                    if session.subject == "local:administrator":
                        from .db import LocalAdministrator
                        from .local_auth import identity as local_identity

                        if not self.settings.local_admin_enabled:
                            raise HTTPException(401, "Local login disabled")
                        account = db.get(LocalAdministrator, "administrator")
                        if account is None:
                            raise HTTPException(401, "Local account unavailable")
                        identity = local_identity(account, session.csrf)
                        if identity.must_change_password and request.url.path not in (
                            "/api/v1/me",
                            "/auth/local/password",
                            "/auth/logout",
                        ):
                            raise HTTPException(
                                403,
                                "Change your initial administrator password before continuing",
                            )
                    else:
                        if not self.settings.oidc_enabled:
                            raise HTTPException(401, "OIDC login disabled")
                        identity = Identity(
                            session.subject,
                            session.name,
                            session.groups,
                            self.settings.role_bindings,
                            session.csrf,
                        )
                    if not identity.permissions():
                        raise HTTPException(403, "No application role assigned")
                    identity.interactive = True
                    if request.method not in ("GET", "HEAD", "OPTIONS"):
                        if request.headers.get(
                            "origin"
                        ) != self.settings.public_url or not secrets.compare_digest(
                            request.headers.get("x-csrf-token", ""), session.csrf
                        ):
                            raise HTTPException(403, "CSRF validation failed")
                    return identity
        raise HTTPException(
            401, "Authentication required", headers={"WWW-Authenticate": "Bearer"}
        )
