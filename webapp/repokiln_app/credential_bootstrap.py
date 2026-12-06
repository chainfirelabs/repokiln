"""Idempotent Helm hook; credential plaintext is read only from projected Secrets."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import uuid

from sqlalchemy import select, text

from .credentials import verifier
from .db import Audit, Credential, database, now
from .identifiers import installation_id, repository_id
from .settings import Settings


def reconcile(
    settings, sessions, specification, secret_root=Path("/bootstrap-secrets")
):
    settings.validate_identities()
    if not isinstance(specification, list):
        raise ValueError("Invalid bootstrap specification")
    desired = {}
    for repo in specification:
        if not isinstance(repo, dict) or not re.fullmatch(
            r"[a-z0-9][a-z0-9-]{0,39}", repo.get("id", "")
        ):
            raise ValueError("Invalid bootstrap repository key")
        repo_id = repository_id(settings, repo["id"])
        for item in repo.get("credentials", []):
            identifier = str(uuid.UUID(item["id"]))
            if identifier != item["id"] or identifier in desired:
                raise ValueError(
                    "Bootstrap credential IDs must be unique canonical UUIDs"
                )
            purpose = item["purpose"]
            if purpose not in ("download", "publish"):
                raise ValueError("Invalid bootstrap credential purpose")
            if purpose == "download" and not (
                repo.get("access", {}).get("enabled")
                and repo["access"].get("mode") == "managedTokens"
            ):
                raise ValueError(
                    "Download bootstrap requires enabled managedTokens access"
                )
            if purpose == "publish" and not (
                repo.get("mode") == "hosted"
                and repo.get("publishing", {}).get("enabled")
            ):
                raise ValueError(
                    "Publishing bootstrap requires an enabled hosted repository"
                )
            expiry = datetime.fromisoformat(item["expiresAt"].replace("Z", "+00:00"))
            if not expiry.tzinfo or expiry <= now():
                raise ValueError(
                    "Bootstrap credential expiry must be a future timezone-aware timestamp"
                )
            name = item["name"]
            if not isinstance(name, str) or not 1 <= len(name) <= 100:
                raise ValueError("Invalid bootstrap credential name")
            try:
                secret = (Path(secret_root) / identifier / "secret").read_text().strip()
            except OSError:
                raise ValueError("Bootstrap credential Secret is unavailable") from None
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", secret):
                raise ValueError(
                    "Bootstrap credentials require 32–128 URL-safe secret characters"
                )
            desired[identifier] = {
                "name": name,
                "purpose": purpose,
                "repositories": [repo_id],
                "expires_at": expiry,
                "verifier": verifier(secret),
            }
    owner = installation_id(settings)
    key = int.from_bytes(
        hashlib.sha256(("bootstrap:" + owner).encode()).digest()[:8], signed=True
    )
    changed = revoked = 0
    with sessions.begin() as db:
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
        for identifier, values in desired.items():
            row = db.get(Credential, identifier)
            if row and (
                row.managed_by != "helm"
                or row.bootstrap_owner != owner
                or row.purpose != values["purpose"]
                or row.repositories != values["repositories"]
            ):
                raise ValueError(
                    "Bootstrap credential ID conflicts with an existing credential; choose a new UUID"
                )
            is_new = row is None
            if is_new:
                row = Credential(
                    id=identifier,
                    managed_by="helm",
                    bootstrap_owner=owner,
                    actor="helm:" + owner,
                    **values,
                )
                db.add(row)
            else:
                if not row.revoked_at and all(
                    getattr(row, name) == value for name, value in values.items()
                ):
                    continue
                for name, value in values.items():
                    setattr(row, name, value)
                row.revoked_at = None
            changed += 1
            db.add(
                Audit(
                    actor="helm:" + owner,
                    action="credential.bootstrap",
                    repository_id=None,
                    result=identifier,
                )
            )
        for row in db.scalars(
            select(Credential).where(
                Credential.managed_by == "helm", Credential.bootstrap_owner == owner
            )
        ):
            if row.id not in desired and not row.revoked_at:
                row.revoked_at = now()
                revoked += 1
                db.add(
                    Audit(
                        actor="helm:" + owner,
                        action="credential.bootstrap.revoke",
                        repository_id=None,
                        result=row.id,
                    )
                )
    return {"updated": changed, "revoked": revoked, "declared": len(desired)}


def main():
    settings = Settings()
    settings.validate()
    engine, sessions = database(settings.database_url)
    try:
        specification = json.loads(os.environ.get("CREDENTIAL_BOOTSTRAP_CONFIG", "[]"))
        result = reconcile(settings, sessions, specification)
        print("Helm credential reconciliation: " + json.dumps(result))
    except Exception:
        # Do not log Secret content, database connection strings or validation inputs.
        raise SystemExit(
            "Credential bootstrap failed; check Secret references, IDs, purpose and expiry"
        ) from None
    finally:
        engine.dispose()
