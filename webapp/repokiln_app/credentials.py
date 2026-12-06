"""Repository credentials are independent of IdP, proxy and signing secrets."""

import base64
import hashlib
import hmac
import secrets
from datetime import timedelta
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from .db import Audit, Credential, Repository, database, now
from .schemas import CredentialCreated, CredentialPage
from .settings import Settings


def verifier(secret):
    # Secrets contain 256 bits of entropy; a digest cannot be used as a password.
    return hashlib.sha256(secret.encode()).hexdigest()


def check(db, identifier, secret, purpose):
    row = db.get(Credential, identifier)
    if (
        not row
        or row.purpose != purpose
        or row.revoked_at
        or row.expires_at <= now()
        or not hmac.compare_digest(row.verifier, verifier(secret))
    ):
        return None
    return row


def credential_view(row):
    return {
        key: getattr(row, key)
        for key in (
            "id",
            "name",
            "purpose",
            "repositories",
            "actor",
            "created_at",
            "expires_at",
            "revoked_at",
            "managed_by",
        )
    }


class NewCredential(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    purpose: str = Field(pattern="^(download|publish)$")
    repositories: list[str] = Field(min_length=1, max_length=100)
    expires_in_days: int = Field(default=30, ge=1, le=365)


def register(app, sessions, current, find_repo):
    def authorized(db, row, identity):
        return all(
            identity.can_manage_credentials(find_repo(db, identifier, identity).key)
            for identifier in row.repositories
        )

    @app.get("/api/v1/download-credentials", response_model=CredentialPage)
    def listing(identity=Depends(current)):
        with sessions() as db:
            rows = db.scalars(
                select(Credential).order_by(Credential.created_at.desc()).limit(1000)
            ).all()
            keys = dict(db.execute(select(Repository.id, Repository.key)).all())
            result = [
                credential_view(row)
                for row in rows
                if all(
                    identifier in keys
                    and identity.can_manage_credentials(keys[identifier])
                    for identifier in row.repositories
                )
            ]
            return {"items": result}

    @app.post(
        "/api/v1/download-credentials",
        status_code=201,
        response_model=CredentialCreated,
    )
    def create(body: NewCredential, identity=Depends(current)):
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            repositories = list(dict.fromkeys(body.repositories))
            for identifier in repositories:
                repo = find_repo(db, identifier, identity)
                if not identity.can_manage_credentials(repo.key):
                    raise HTTPException(
                        403, "Repository credential administration permission required"
                    )
                if repo.archived:
                    raise HTTPException(409, "Repository is archived")
                if repo.config.get("bootstrap", {}).get("enabled"):
                    raise HTTPException(
                        409, "Repository credentials are managed by Helm"
                    )
                if body.purpose == "download" and not (
                    repo.config.get("access", {}).get("enabled")
                    and repo.config["access"].get("mode") == "managedTokens"
                ):
                    raise HTTPException(
                        409,
                        "Managed download credentials are not enabled for this repository",
                    )
                if body.purpose == "publish" and not repo.config.get(
                    "publishing", {}
                ).get("enabled"):
                    raise HTTPException(409, "Hosted publishing is not enabled")
            secret = secrets.token_urlsafe(32)
            row = Credential(
                name=body.name,
                purpose=body.purpose,
                repositories=repositories,
                actor=identity.subject,
                verifier=verifier(secret),
                expires_at=now() + timedelta(days=body.expires_in_days),
            )
            db.add(row)
            db.flush()
            db.add(
                Audit(actor=identity.subject, action="credential.create", result=row.id)
            )
            result = credential_view(row)
            result["secret"] = secret
            result["username"] = row.id
            if body.purpose == "publish":
                result["bearerToken"] = "rpk_" + row.id + "." + secret
            return result

    @app.post("/api/v1/download-credentials/{identifier}/revoke", status_code=204)
    def revoke(identifier: str, identity=Depends(current)):
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            row = db.get(Credential, identifier)
            if not row or not authorized(db, row, identity):
                raise HTTPException(404, "Credential not found")
            if row.managed_by == "helm":
                raise HTTPException(
                    409,
                    "Credential is managed by Helm; update its bootstrap configuration",
                )
            row.revoked_at = now()
            db.add(
                Audit(actor=identity.subject, action="credential.revoke", result=row.id)
            )
        return Response(status_code=204)


def create_authorizer(settings=None):
    settings = settings or Settings()
    settings.validate()
    engine, sessions = database(settings.database_url)
    app = FastAPI(
        title="Internal repository authorization",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.get("/healthz")
    def health():
        return {"status": "ok"}

    @app.get("/authorize/{repository_key}")
    def authorize(repository_key: str, request: Request):
        if not repository_key.replace("-", "").isalnum() or len(repository_key) > 40:
            raise HTTPException(403, "Forbidden")
        try:
            caller = (
                (Path(settings.download_callers) / repository_key / "token")
                .read_text()
                .strip()
            )
            if len(caller) < 32 or not hmac.compare_digest(
                request.headers.get("x-repokiln-caller", ""), caller
            ):
                raise HTTPException(403, "Forbidden")
            authorization = request.headers.get("authorization", "")
            scheme, _, value = authorization.partition(" ")
            if scheme.lower() != "basic" or len(value) > 1024:
                raise ValueError()
            identifier, secret = (
                base64.b64decode(value, validate=True).decode().split(":", 1)
            )
        except HTTPException:
            raise
        except (OSError, ValueError, UnicodeError):
            raise HTTPException(
                401,
                "Credentials required",
                headers={"WWW-Authenticate": 'Basic realm="Private repository"'},
            ) from None
        try:
            with sessions() as db:
                repo = db.scalar(
                    select(Repository).where(
                        Repository.key == repository_key, Repository.archived.is_(False)
                    )
                )
                if (
                    not repo
                    or not repo.config.get("access", {}).get("enabled")
                    or repo.config["access"].get("mode") != "managedTokens"
                ):
                    raise HTTPException(403, "Forbidden")
                row = check(db, identifier, secret, "download")
                if not row:
                    raise HTTPException(
                        401,
                        "Invalid credentials",
                        headers={
                            "WWW-Authenticate": 'Basic realm="Private repository"'
                        },
                    )
                if repo.id not in row.repositories:
                    raise HTTPException(403, "Forbidden")
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Authorization unavailable") from None
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    return app
