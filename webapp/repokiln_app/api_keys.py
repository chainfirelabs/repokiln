"""Personal API keys: bearer tokens a signed-in user creates for scripts and CI.

A key acts for its owner with a role capped at viewer or operator, on chosen
repositories or on all of them, until it expires (or never, if the owner chose
that) or is revoked. Only a SHA-256 verifier of the 256-bit secret is stored.
Keys are managed only from a signed-in browser session, so a key (or any other
bearer token) cannot create, list or revoke keys. A key stops working when its
owner's login method is turned off: local administrator keys need the local
account, OIDC keys need OIDC. An OIDC owner's group changes do not reach a key
already issued; revoke it, or rely on its expiry.
"""

import hmac
import secrets
from datetime import timedelta

from fastapi import Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import select, update

from .credentials import verifier
from .db import ApiKey, Audit, LocalAdministrator, Repository, now
from .schemas import ApiKeyCreated, ApiKeyPage

PREFIX = "rpka_"
ROLES = {
    "viewer": {"viewer", "operator", "publisher", "administrator"},
    "operator": {"operator", "administrator"},
}
LOCAL_SUBJECT = "local:administrator"
# Record use at most this often: a busy script should not write on every call.
LAST_USED_RESOLUTION = timedelta(minutes=1)


class NewApiKey(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    role: str = Field(pattern="^(viewer|operator)$")
    # Repository IDs, or ["*"] for every repository, present and future.
    repositories: list[str] = Field(min_length=1, max_length=100)
    # Days until the key expires; null for a key that never expires.
    expires_in_days: int | None = Field(default=90, ge=1, le=365)


def view(row):
    return {
        key: getattr(row, key)
        for key in (
            "id",
            "name",
            "owner",
            "owner_name",
            "role",
            "repositories",
            "created_at",
            "expires_at",
            "revoked_at",
            "last_used_at",
        )
    }


def covers_all(identity, roles):
    """Whether the identity holds one of these roles on every repository."""
    return any(
        identity.bindings.get(group, {}).get("role") in roles
        and "*" in identity.bindings.get(group, {}).get("repositories", [])
        for group in identity.groups
    )


def authenticate(sessions, settings, token):
    from .auth import Identity

    failure = HTTPException(
        401, "Invalid API key", headers={"WWW-Authenticate": "Bearer"}
    )
    identifier, _, secret = token[len(PREFIX) :].partition(".")
    if len(identifier) != 36 or not secret or len(secret) > 128:
        raise failure
    with sessions() as db:
        row = db.get(ApiKey, identifier)
        if (
            row is None
            or row.revoked_at is not None
            or (row.expires_at is not None and row.expires_at <= now())
            or not hmac.compare_digest(row.verifier, verifier(secret))
        ):
            raise failure
        if row.owner == LOCAL_SUBJECT:
            if (
                not settings.local_admin_enabled
                or db.get(LocalAdministrator, "administrator") is None
            ):
                raise failure
        elif not settings.oidc_enabled:
            raise failure
        if row.repositories == ["*"]:
            keys = ["*"]
        else:
            keys = list(
                db.scalars(
                    select(Repository.key).where(
                        Repository.id.in_(row.repositories),
                        Repository.archived.is_(False),
                    )
                )
            )
        stale = (
            row.last_used_at is None or now() - row.last_used_at > LAST_USED_RESOLUTION
        )
    if stale:
        with sessions.begin() as db:
            db.execute(
                update(ApiKey).where(ApiKey.id == row.id).values(last_used_at=now())
            )
    return Identity(
        "apikey:" + row.id,
        f"{row.owner_name} (API key: {row.name})"[:200],
        ["__apikey__"],
        {"__apikey__": {"role": row.role, "repositories": keys}},
        auth_method="apikey",
    )


def register(app, sessions, current, find_repo):
    def signed_in(identity):
        if not identity.interactive:
            raise HTTPException(
                403, "API keys can only be managed from a signed-in browser session"
            )
        return identity

    def administers_all(identity):
        return covers_all(identity, {"administrator"})

    @app.get("/api/v1/api-keys", response_model=ApiKeyPage)
    def listing(identity=Depends(current)):
        signed_in(identity)
        with sessions() as db:
            query = select(ApiKey).order_by(ApiKey.created_at.desc()).limit(1000)
            if not administers_all(identity):
                query = query.where(ApiKey.owner == identity.subject)
            return {"items": [view(row) for row in db.scalars(query)]}

    @app.post("/api/v1/api-keys", status_code=201, response_model=ApiKeyCreated)
    def create(body: NewApiKey, identity=Depends(current)):
        signed_in(identity)
        repositories = list(dict.fromkeys(body.repositories))
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            if "*" in repositories:
                if repositories != ["*"]:
                    raise HTTPException(
                        422, "Use either all repositories or a list of repositories"
                    )
                if not covers_all(identity, ROLES[body.role]):
                    raise HTTPException(
                        403,
                        f"You need the {body.role} role on every repository"
                        " to create this key",
                    )
            else:
                for identifier in repositories:
                    repo = find_repo(
                        db, identifier, identity, trigger=body.role == "operator"
                    )
                    if repo.archived:
                        raise HTTPException(409, "Repository is archived")
            secret = secrets.token_urlsafe(32)
            row = ApiKey(
                name=body.name,
                verifier=verifier(secret),
                owner=identity.subject,
                owner_name=identity.name[:200],
                role=body.role,
                repositories=repositories,
                created_at=now(),
                expires_at=(
                    None
                    if body.expires_in_days is None
                    else now() + timedelta(days=body.expires_in_days)
                ),
            )
            db.add(row)
            db.flush()
            db.add(Audit(actor=identity.subject, action="apikey.create", result=row.id))
            return {**view(row), "token": PREFIX + row.id + "." + secret}

    @app.post("/api/v1/api-keys/{identifier}/revoke", status_code=204)
    def revoke(identifier: str, identity=Depends(current)):
        signed_in(identity)
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            row = db.get(ApiKey, identifier, with_for_update=True)
            if row is None or not (
                row.owner == identity.subject or administers_all(identity)
            ):
                raise HTTPException(404, "API key not found")
            if row.revoked_at is None:
                row.revoked_at = now()
                db.add(
                    Audit(actor=identity.subject, action="apikey.revoke", result=row.id)
                )
        return Response(status_code=204)
