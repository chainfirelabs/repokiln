"""Primary control plane. Peer credentials never authorize user/admin APIs."""

import asyncio
import hashlib
import hmac
import json
import secrets
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
from fastapi import Depends, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select

from .db import ACTIVE, Audit, ReplicationPeer, Repository, Run, now


class NewPeer(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class AssignmentUpdate(BaseModel):
    revision: int = Field(ge=1)
    repositories: list[str] = Field(max_length=500)
    enabled: bool = True


class Slot(BaseModel):
    source: str = Field(min_length=1, max_length=200)
    kind: str = Field(pattern="^(apt|rpm|apk|pacman)$")
    protected: bool


class Contact(BaseModel):
    protocol: int = 1
    public_url: str = Field(default="", max_length=500)
    slots: list[Slot] = Field(default_factory=list, max_length=500)
    reports: dict[str, dict] = Field(default_factory=dict, max_length=500)


def token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def require_admin(identity):
    if not any(
        identity.bindings.get(g, {}).get("role") == "administrator"
        and "*" in identity.bindings.get(g, {}).get("repositories", [])
        for g in identity.groups
    ):
        raise HTTPException(403, "Installation administrator required")


def latest_snapshot(db, repo):
    return db.scalar(
        select(Run)
        .where(
            Run.repository_id == repo.id,
            Run.operation == "snapshot",
            Run.state == "succeeded",
            Run.config_hash == repo.config_hash,
        )
        .order_by(Run.requested_at.desc())
        .limit(1)
    )


def eligible(peer, repo):
    return (
        peer is not None
        and getattr(peer, "enabled", True)
        and repo is not None
        and not repo.archived
        and repo.id in peer.assignments
        and repo.config.get("replication", {}).get("export", False)
        and any(
            s["source"] == repo.key
            and s["kind"] == repo.kind
            and (not repo.config.get("access", {}).get("enabled") or s["protected"])
            for s in peer.slots
        )
    )


def peer_catalog(db, peer):
    items = []
    for repo in db.scalars(
        select(Repository).where(Repository.archived.is_(False)).order_by(Repository.id)
    ):
        if not eligible(peer, repo):
            continue
        snapshot = latest_snapshot(db, repo)
        items.append(
            {
                "repository": repo.id,
                "source": repo.key,
                "name": repo.name,
                "kind": repo.kind,
                "private": bool(repo.config.get("access", {}).get("enabled")),
                "generation": snapshot.id if snapshot else None,
            }
        )
    # Desired-state token is durable across API restarts; no event can be lost.
    value = {"protocol": 1, "revision": peer.revision, "items": items}
    value["cursor"] = hashlib.sha256(
        json.dumps(value, sort_keys=True).encode()
    ).hexdigest()
    return value


def register(app, settings, sessions, current):
    from .capacity import Capacity

    polls = Capacity(total=16, per_caller=1)
    transfers = Capacity(total=8, per_caller=2)

    def primary():
        if settings.replication_role != "primary":
            raise HTTPException(404, "Primary replication is disabled")

    def peer_id(request: Request):
        primary()
        try:
            raw = request.headers.get("authorization", "").removeprefix("Bearer rpl_")
            identifier, secret = raw.split(".", 1)
            with sessions() as db:
                row = db.get(ReplicationPeer, identifier)
                if (
                    not row
                    or not row.enabled
                    or not hmac.compare_digest(row.verifier, token_digest(secret))
                ):
                    raise ValueError()
            return identifier
        except (ValueError, TypeError):
            raise HTTPException(401, "Invalid replication credential") from None

    def transfer_slot(identifier=Depends(peer_id)):
        with transfers.slot(identifier):
            yield

    def poll_catalog(request, identifier):
        peer_id(request)
        with sessions.begin() as db:
            peer = db.get(ReplicationPeer, identifier)
            if not peer or not peer.enabled:
                raise HTTPException(401, "Replica disabled")
            result = peer_catalog(db, peer)
            if not peer.last_seen or now() - peer.last_seen > timedelta(seconds=15):
                peer.last_seen = now()
            return result

    @app.get("/api/v1/replication")
    def status(identity=Depends(current)):
        require_admin(identity)
        result = {"role": settings.replication_role, "peers": [], "repositories": []}
        if settings.replication_role != "primary":
            return result
        with sessions() as db:
            repos = db.scalars(select(Repository)).all()
            result["repositories"] = [
                {
                    "id": r.id,
                    "name": r.name,
                    "source": r.key,
                    "kind": r.kind,
                    "private": bool(r.config.get("access", {}).get("enabled")),
                    "enabled": bool(
                        not r.archived and r.config.get("replication", {}).get("export")
                    ),
                    "archived": r.archived,
                }
                for r in repos
            ]
            for peer in db.scalars(
                select(ReplicationPeer).order_by(ReplicationPeer.created_at)
            ):
                cat = peer_catalog(db, peer)
                result["peers"].append(
                    {
                        "id": peer.id,
                        "name": peer.name,
                        "enabled": peer.enabled,
                        "revision": peer.revision,
                        "last_seen": peer.last_seen,
                        "public_url": peer.public_url,
                        "slots": peer.slots,
                        "assignments": peer.assignments,
                        "reports": peer.reports,
                        "desired": cat["items"],
                        "connected": bool(
                            peer.enabled
                            and peer.last_seen
                            and now() - peer.last_seen < timedelta(seconds=90)
                        ),
                    }
                )
        return result

    @app.post("/api/v1/replication/peers", status_code=201)
    def create(body: NewPeer, identity=Depends(current)):
        primary()
        require_admin(identity)
        identifier, secret = str(uuid.uuid4()), secrets.token_urlsafe(32)
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            if len(db.scalars(select(ReplicationPeer.id)).all()) >= 500:
                raise HTTPException(409, "Replica enrollment limit reached")
            db.add(
                ReplicationPeer(
                    id=identifier, name=body.name, verifier=token_digest(secret)
                )
            )
            db.add(
                Audit(
                    actor=identity.subject,
                    result="accepted",
                    action="replica.enroll",
                    repository_id=None,
                    details={"peer": identifier},
                )
            )
        return {
            "id": identifier,
            "token": secret,
            "authorization": "rpl_" + identifier + "." + secret,
        }

    @app.put("/api/v1/replication/peers/{identifier}")
    def assign(identifier: str, body: AssignmentUpdate, identity=Depends(current)):
        primary()
        require_admin(identity)
        with sessions.begin() as db:
            peer = db.scalar(
                select(ReplicationPeer)
                .where(ReplicationPeer.id == identifier)
                .with_for_update()
            )
            if not peer:
                raise HTTPException(404, "Replica not found")
            if peer.revision != body.revision:
                raise HTTPException(409, "Assignments changed; refresh before saving")
            assignments = list(dict.fromkeys(body.repositories))
            for repo_id in assignments:
                repo = db.get(Repository, repo_id)
                # Allow retaining a selection while a replica is offline, but not unsafe new selections.
                candidate = type(
                    "Peer", (), {"assignments": assignments, "slots": peer.slots}
                )()
                if not eligible(candidate, repo):
                    raise HTTPException(
                        422,
                        "Repository is not exported or replica has no compatible protected destination",
                    )
            previous = list(peer.assignments)
            peer.assignments, peer.enabled = assignments, body.enabled
            peer.revision += 1
            db.add(
                Audit(
                    actor=identity.subject,
                    result="accepted",
                    action="replica.assign",
                    details={
                        "peer": identifier,
                        "repositories": assignments,
                        "previous": previous,
                        "enabled": body.enabled,
                    },
                )
            )
            return {"revision": peer.revision}

    @app.post("/api/v1/replication/peers/{identifier}/rotate")
    def rotate(identifier: str, identity=Depends(current)):
        primary()
        require_admin(identity)
        secret = secrets.token_urlsafe(32)
        with sessions.begin() as db:
            peer = db.get(ReplicationPeer, identifier)
            if not peer:
                raise HTTPException(404, "Replica not found")
            peer.verifier, peer.revision = token_digest(secret), peer.revision + 1
            db.add(
                Audit(
                    actor=identity.subject,
                    result="accepted",
                    action="replica.rotate",
                    details={"peer": identifier},
                )
            )
        return {"token": secret}

    @app.post("/api/v1/replication/peers/{identifier}/sync", status_code=202)
    def sync_now(identifier: str, identity=Depends(current)):
        primary()
        require_admin(identity)
        with sessions.begin() as db:
            peer = db.scalar(
                select(ReplicationPeer)
                .where(ReplicationPeer.id == identifier)
                .with_for_update()
            )
            if not peer or not peer.enabled:
                raise HTTPException(404, "Enabled replica not found")
            if any(r.get("state") in ACTIVE for r in peer.reports.values()):
                raise HTTPException(
                    409, "Replica is already transferring; request was not queued"
                )
            peer.revision += 1
            db.add(
                Audit(
                    actor=identity.subject,
                    result="accepted",
                    action="replica.sync",
                    details={"peer": identifier},
                )
            )
        return {"status": "requested", "delivery": "next authenticated long poll"}

    @app.post("/api/v1/replication/contact")
    def contact(body: Contact, identifier=Depends(peer_id)):
        if body.protocol != 1:
            raise HTTPException(409, "Unsupported replication protocol")
        if body.public_url:
            from urllib.parse import urlsplit

            parsed = urlsplit(body.public_url)
            if (
                parsed.scheme != "https"
                or not parsed.hostname
                or parsed.username
                or parsed.password
                or parsed.query
                or parsed.fragment
                or parsed.path not in ("", "/")
            ):
                raise HTTPException(422, "Replica public URL must be an HTTPS origin")
        # Bound reports and store only explicitly allowed telemetry, never supplied credentials/URLs.
        reports = {
            k: {
                field: v
                for field, v in value.items()
                if field in ("state", "applied", "run", "files", "bytes", "error")
                and isinstance(v, (str, int, type(None)))
                and len(str(v)) <= 500
            }
            for k, value in body.reports.items()
            if len(k) <= 200
        }
        with sessions.begin() as db:
            peer = db.get(ReplicationPeer, identifier)
            peer.public_url = body.public_url.rstrip("/")
            peer.last_seen, peer.slots, peer.reports = (
                now(),
                [s.model_dump() for s in body.slots],
                reports,
            )
            return peer_catalog(db, peer)

    @app.get("/api/v1/replication/changes")
    async def changes(
        request: Request, cursor: str = "", wait: int = 25, identifier=Depends(peer_id)
    ):
        # Workers check assignment before transfer and activation while their
        # controller holds a long poll. Immediate reads must never compete for
        # that poll slot; authentication and current assignment checks still run.
        if wait <= 0 or not cursor:
            return await asyncio.to_thread(poll_catalog, request, identifier)
        with polls.slot(identifier):
            deadline = asyncio.get_running_loop().time() + max(0, min(wait, 25))
            while True:
                result = await asyncio.to_thread(poll_catalog, request, identifier)
                if (
                    result["cursor"] != cursor
                    or asyncio.get_running_loop().time() >= deadline
                ):
                    return result
                if await request.is_disconnected():
                    return result
                await asyncio.sleep(1)

    @app.get("/api/v1/replication/content/{repository}/{generation}/{path:path}")
    def content(
        repository: str,
        generation: str,
        path: str,
        identifier=Depends(peer_id),
        _slot=Depends(transfer_slot),
    ):
        try:
            uuid.UUID(generation)
        except ValueError:
            raise HTTPException(404, "Generation not found") from None
        with sessions() as db:
            peer, repo = (
                db.get(ReplicationPeer, identifier),
                db.get(Repository, repository),
            )
            if not eligible(peer, repo):
                raise HTTPException(404, "Assigned repository not found")
            run = db.get(Run, generation)
            if (
                not run
                or run.repository_id != repo.id
                or run.operation != "snapshot"
                or run.state != "succeeded"
            ):
                raise HTTPException(404, "Generation not found")
            gateway = repo.config["replication"]["gateway"]
            key = repo.key
        # Only trusted Helm catalog destinations; never contact a peer-advertised URL.
        try:
            token = (
                (Path(settings.replication_callers) / key / "token").read_text().strip()
            )
            if len(token) < 32:
                raise ValueError()
        except (OSError, ValueError):
            raise HTTPException(
                503, "Snapshot gateway credential unavailable"
            ) from None
        http = httpx.Client(timeout=60, trust_env=False, follow_redirects=False)
        try:
            request = http.build_request(
                "GET",
                gateway + "/" + generation + "/" + path,
                headers={"Authorization": "Bearer " + token},
            )
            response = http.send(request, stream=True)
            if response.status_code != 200:
                response.close()
                http.close()
                raise HTTPException(
                    410,
                    "Snapshot expired or file unavailable; refresh assigned generation",
                )
        except httpx.HTTPError:
            http.close()
            raise HTTPException(503, "Snapshot gateway unavailable") from None

        def stream():
            try:
                yield from response.iter_bytes(1024 * 1024)
            finally:
                response.close()
                http.close()

        return StreamingResponse(
            stream(),
            media_type="application/octet-stream",
            headers={"Content-Length": response.headers["content-length"]}
            if "content-length" in response.headers
            else {},
        )
