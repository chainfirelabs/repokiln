"""Secret-bootstrapped local administrator; no shipped universal password."""

import hashlib
import hmac
import secrets
import threading
from datetime import timedelta

from fastapi import Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import delete, select, update
from sqlalchemy.dialects.postgresql import insert

from .db import Audit, BrowserSession, LocalAdministrator, now

SUBJECT = "local:administrator"


def password_hash(password):
    salt = secrets.token_bytes(32)
    result = hashlib.scrypt(
        password.encode(), salt=salt, n=131072, r=8, p=1, maxmem=268435456, dklen=32
    )
    return "scrypt$131072$8$1$" + salt.hex() + "$" + result.hex()


def verify(password, encoded):
    try:
        scheme, n, r, p, salt, expected = encoded.split("$")
        if (
            (scheme, n, r, p) != ("scrypt", "131072", "8", "1")
            or len(salt) != 64
            or len(expected) != 64
        ):
            return False
        value = hashlib.scrypt(
            password.encode(),
            salt=bytes.fromhex(salt),
            n=131072,
            r=8,
            p=1,
            maxmem=268435456,
            dklen=32,
        )
        return hmac.compare_digest(value, bytes.fromhex(expected))
    except (ValueError, TypeError):
        return False


def bootstrap(settings, sessions):
    if not settings.local_admin_enabled:
        return
    with sessions.begin() as db:
        if db.get(LocalAdministrator, "administrator"):
            return  # A changed bootstrap Secret must never reset a chosen password.
        db.execute(
            insert(LocalAdministrator)
            .values(
                id="administrator",
                username=settings.local_admin_username,
                password_hash=password_hash(settings.local_admin_password),
                must_change_password=True,
                failed_attempts=0,
                updated_at=now(),
            )
            .on_conflict_do_nothing(index_elements=["id"])
        )


def identity(account, csrf=None):
    from .auth import Identity

    return Identity(
        SUBJECT,
        account.username,
        ["local-administrator"],
        {"local-administrator": {"role": "administrator", "repositories": ["*"]}},
        csrf,
        auth_method="local",
        must_change_password=account.must_change_password,
    )


def origin(request, settings):
    if request.headers.get("origin") != settings.public_url:
        raise HTTPException(403, "Same-origin request required")


class Login(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=1024)


class ChangePassword(BaseModel):
    current_password: SecretStr = Field(min_length=1, max_length=1024)
    new_password: SecretStr = Field(min_length=16, max_length=1024)


def register(app, settings, sessions, authentication, current):
    hash_slot = threading.BoundedSemaphore(1)

    @app.get("/auth/options")
    def options():
        return {
            "localEnabled": settings.local_admin_enabled,
            "oidcEnabled": settings.oidc_enabled,
        }

    @app.post("/auth/local/login")
    def login(body: Login, request: Request):
        if not settings.local_admin_enabled:
            raise HTTPException(404, "Local login disabled")
        origin(request, settings)
        from .login_limits import reserve

        if not hash_slot.acquire(blocking=False):
            raise HTTPException(
                429, "Login verification busy", headers={"Retry-After": "2"}
            )
        try:
            reserve(sessions, request, settings)
            # Never hold a database connection or row lock during scrypt.
            with sessions() as db:
                account = db.get(LocalAdministrator, "administrator")
                if account is None:
                    raise HTTPException(503, "Local account has not been initialized")
                encoded = account.password_hash
            password_ok = verify(body.password.get_secret_value(), encoded)
        finally:
            hash_slot.release()
        accepted, user, secret = False, None, None
        with sessions.begin() as db:
            account = db.scalar(
                select(LocalAdministrator)
                .where(LocalAdministrator.id == "administrator")
                .with_for_update()
            )
            if account is None:
                raise HTTPException(503, "Local account has not been initialized")
            if hmac.compare_digest(encoded, account.password_hash):
                accepted = (
                    hmac.compare_digest(
                        body.username.encode(), account.username.encode()
                    )
                    and password_ok
                )
                if accepted:
                    account.failed_attempts, account.locked_until = 0, None
                    user = identity(account)
                    secret = authentication.new_session(db, user)
                else:
                    account.failed_attempts += 1
            account.locked_until = None  # Old account-wide lockouts no longer apply.
            db.add(
                Audit(
                    actor=SUBJECT,
                    action="local.login",
                    result="succeeded" if accepted else "denied",
                )
            )
        if not accepted:
            raise HTTPException(401, "Invalid username or password")
        response = JSONResponse(
            {"authenticated": True, "must_change_password": user.must_change_password}
        )
        authentication.session_cookie(response, secret)
        request.session.clear()
        return response

    @app.post("/auth/local/password")
    def change(body: ChangePassword, request: Request, user=Depends(current)):
        if not settings.local_admin_enabled or user.auth_method != "local":
            raise HTTPException(403, "Local administrator session required")
        origin(request, settings)
        error = None
        with sessions.begin() as db:
            account = db.scalar(
                select(LocalAdministrator)
                .where(LocalAdministrator.id == "administrator")
                .with_for_update()
            )
            if account.locked_until and account.locked_until > now():
                error = (429, "Local login temporarily locked; try again later")
            elif not verify(
                body.current_password.get_secret_value(), account.password_hash
            ):
                account.failed_attempts += 1
                if account.failed_attempts >= 5:
                    account.locked_until = now() + timedelta(minutes=15)
                    account.failed_attempts = 0
                db.add(
                    Audit(
                        actor=SUBJECT, action="local.password.change", result="denied"
                    )
                )
                error = (401, "Current password is incorrect")
            else:
                new = body.new_password.get_secret_value()
                if verify(new, account.password_hash):
                    error = (422, "Choose a different password")
                else:
                    account.password_hash = password_hash(new)
                    account.must_change_password = False
                    account.failed_attempts, account.locked_until = 0, None
                    account.updated_at = now()
                    db.execute(
                        delete(BrowserSession).where(BrowserSession.subject == SUBJECT)
                    )
                    secret = authentication.new_session(db, identity(account))
                    db.add(
                        Audit(
                            actor=SUBJECT,
                            action="local.password.change",
                            result="succeeded",
                        )
                    )
        if error:
            raise HTTPException(*error)
        response = JSONResponse({"changed": True})
        authentication.session_cookie(response, secret)
        return response


def reset_password(sessions, password):
    if not 16 <= len(password) <= 1024:
        raise ValueError("Temporary password must contain 16–1024 characters")
    with sessions.begin() as db:
        account = db.scalar(
            select(LocalAdministrator)
            .where(LocalAdministrator.id == "administrator")
            .with_for_update()
        )
        if account is None:
            raise ValueError("Local administrator has not been initialized")
        account.password_hash = password_hash(password)
        account.must_change_password = True
        account.failed_attempts, account.locked_until = 0, None
        account.updated_at = now()
        db.execute(delete(BrowserSession).where(BrowserSession.subject == SUBJECT))
        # Recovery assumes the account may be compromised: its API keys go too.
        from .db import ApiKey

        db.execute(
            update(ApiKey)
            .where(ApiKey.owner == SUBJECT, ApiKey.revoked_at.is_(None))
            .values(revoked_at=now())
        )
        db.add(
            Audit(
                actor="system:local-recovery",
                action="local.password.reset",
                result="succeeded",
            )
        )


def recovery():
    import getpass

    from .db import database
    from .settings import Settings

    settings = Settings()
    settings.validate()
    password = getpass.getpass("New temporary administrator password: ")
    if password != getpass.getpass("Confirm temporary password: "):
        raise SystemExit("Passwords do not match")
    engine, sessions = database(settings.database_url)
    try:
        reset_password(sessions, password)
    finally:
        engine.dispose()
    print(
        "Local password reset; all local sessions and API keys revoked."
        " Change this password after signing in."
    )
