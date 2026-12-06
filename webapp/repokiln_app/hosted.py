import asyncio
import re
import uuid
from pathlib import Path

import httpx
from fastapi import Depends, HTTPException, Query, Request
from sqlalchemy import select, tuple_
from sqlalchemy.exc import IntegrityError

from .db import ACTIVE, Artifact, Audit, Event, Run, now


def artifact_view(row):
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


from .schemas import ArtifactPage, ArtifactView


def register(app, sessions, settings, current, find_repo):
    def allowed(repo, identity):
        if repo.kind not in ("apt", "rpm"):
            raise HTTPException(
                409, "Hosted publishing is not supported for this format"
            )
        if (
            repo.archived
            or repo.config.get("mode", "mirror") != "hosted"
            or not repo.config.get("publishing", {}).get("enabled")
        ):
            raise HTTPException(409, "Hosted publishing is not enabled")
        if not identity.can_publish(repo.key):
            raise HTTPException(403, "Publisher permission required")

    @app.get("/api/v1/repositories/{identifier}/packages", response_model=ArtifactPage)
    def packages(
        identifier: str,
        include_retired: bool = False,
        limit: int = Query(200, ge=1, le=500),
        cursor: str | None = None,
        identity=Depends(current),
    ):
        from .controller import date
        from .cursors import decode, encode

        with sessions() as db:
            repo = find_repo(db, identifier, identity)
            filters = {"repository": identifier, "retired": include_retired}
            query = select(Artifact).where(Artifact.repository_id == repo.id)
            if not include_retired:
                query = query.where(Artifact.state != "retired")
            if cursor:
                stamp, last_id = decode(
                    settings.session_secret,
                    cursor,
                    "artifacts",
                    identity.subject,
                    filters,
                )
                query = query.where(
                    tuple_(Artifact.created_at, Artifact.id) < (date(stamp), last_id)
                )
            rows = db.scalars(
                query.order_by(Artifact.created_at.desc(), Artifact.id.desc()).limit(
                    limit + 1
                )
            ).all()
            more = len(rows) > limit
            rows = rows[:limit]
            return {
                "items": [artifact_view(row) for row in rows],
                "next_cursor": encode(
                    settings.session_secret,
                    "artifacts",
                    identity.subject,
                    filters,
                    [rows[-1].created_at.isoformat(), rows[-1].id],
                )
                if more
                else None,
            }

    @app.post(
        "/api/v1/repositories/{identifier}/uploads",
        status_code=201,
        response_model=ArtifactView,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {
                    "application/octet-stream": {
                        "schema": {"type": "string", "format": "binary"}
                    }
                },
            }
        },
    )
    async def upload(identifier: str, request: Request, identity=Depends(current)):
        def lookup():
            with sessions() as db:
                repo = find_repo(db, identifier, identity)
                allowed(repo, identity)
                config = dict(repo.config)
                key = repo.key
            return config, key

        config, key = await asyncio.to_thread(lookup)
        try:
            length = int(request.headers.get("content-length", "0"))
        except ValueError:
            raise HTTPException(411, "Content-Length required") from None
        if length <= 0 or length > config["publishing"].get(
            "maxUploadBytes", 536870912
        ):
            raise HTTPException(413, "Package size exceeds repository limit")

        def reserve_upload():
            with sessions.begin() as db:
                from .limits import mutation

                mutation(db, identity.subject)
                db.add(
                    Audit(
                        actor=identity.subject,
                        action="package.upload.started",
                        repository_id=identifier,
                        result="started",
                    )
                )

        await asyncio.to_thread(reserve_upload)
        try:
            token = (Path(settings.intake_callers) / key / "token").read_text().strip()
            if len(token) < 32:
                raise OSError()
        except OSError:
            raise HTTPException(503, "Repository intake is unavailable") from None
        received = 0

        async def content():
            nonlocal received
            async for chunk in request.stream():
                received += len(chunk)
                if received > length:
                    raise HTTPException(413, "Upload exceeded declared size")
                yield chunk
            if received != length:
                raise HTTPException(422, "Incomplete upload")

        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(300, connect=5), follow_redirects=False
            ) as client:
                response = await client.post(
                    config["intakeURL"] + "/uploads",
                    content=content(),
                    headers={"Content-Length": str(length), "X-repokiln-Caller": token},
                )
            if response.status_code != 201:
                raise HTTPException(422, "Package intake rejected the upload")
            metadata = response.json()
            if (
                metadata["size"] != length
                or not re.fullmatch("[a-f0-9]{64}", metadata["sha256"])
                or any(
                    not isinstance(metadata.get(field), str)
                    for field in ("name", "version", "architecture")
                )
            ):
                raise ValueError()
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "Package intake unavailable") from None

        def save():
            try:
                with sessions.begin() as db:
                    from .limits import mutation

                    mutation(db, identity.subject)
                    repo = find_repo(db, identifier, identity, lock=True)
                    allowed(repo, identity)
                    existing = db.scalar(
                        select(Artifact).where(
                            Artifact.repository_id == identifier,
                            Artifact.sha256 == metadata["sha256"],
                        )
                    )
                    if existing:
                        return artifact_view(existing)
                    row = Artifact(
                        repository_id=identifier,
                        actor=identity.subject,
                        **{
                            field: metadata[field]
                            for field in (
                                "name",
                                "version",
                                "architecture",
                                "size",
                                "sha256",
                            )
                        },
                    )
                    db.add(row)
                    db.flush()
                    db.add(
                        Audit(
                            actor=identity.subject,
                            action="package.upload",
                            repository_id=identifier,
                            result=row.id,
                        )
                    )
                    return artifact_view(row)
            except IntegrityError:
                raise HTTPException(
                    409, "Package identity already exists with different content"
                ) from None

        return await asyncio.to_thread(save)

    @app.post(
        "/api/v1/repositories/{identifier}/packages/{artifact_id}/retire",
        status_code=202,
    )
    def retire(identifier: str, artifact_id: str, identity=Depends(current)):
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            repo = find_repo(db, identifier, identity, lock=True)
            allowed(repo, identity)
            if db.scalar(
                select(Run.id)
                .where(Run.repository_id == identifier, Run.state.in_(ACTIVE))
                .limit(1)
            ):
                raise HTTPException(
                    409, "Publication active; retirement was not queued"
                )
            row = db.get(Artifact, artifact_id)
            if not row or row.repository_id != identifier:
                raise HTTPException(404, "Artifact not found")
            row.state = "retire_requested"
            db.add(
                Audit(
                    actor=identity.subject,
                    action="package.retire_requested",
                    repository_id=identifier,
                    result=row.id,
                )
            )
            return {
                "id": row.id,
                "state": row.state,
                "detail": "Publish a new generation to remove this package from indexes",
            }

    @app.post(
        "/api/v1/repositories/{identifier}/publications/{source_id}/restore",
        status_code=202,
    )
    def restore(
        identifier: str, source_id: str, request: Request, identity=Depends(current)
    ):
        key = request.headers.get("idempotency-key", "")
        if (
            not 1 <= len(key) <= 128
            or request.headers.get("content-length", "0") != "0"
        ):
            raise HTTPException(422, "Idempotency-Key and an empty body required")
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            repo = find_repo(db, identifier, identity, lock=True)
            allowed(repo, identity)
            prior = db.scalar(
                select(Run).where(
                    Run.repository_id == identifier,
                    Run.actor == identity.subject,
                    Run.idempotency_key == key,
                )
            )
            if prior:
                if prior.payload.get("restore_generation") != source_id:
                    raise HTTPException(
                        409, "Idempotency key has incompatible parameters"
                    )
                return {
                    "id": prior.id,
                    "state": prior.state,
                    "statusUrl": "/api/v1/runs/" + prior.id,
                }
            source = db.get(Run, source_id)
            if (
                not source
                or source.repository_id != identifier
                or source.operation != "publish"
                or source.state != "succeeded"
            ):
                raise HTTPException(404, "Successful publication not found")
            if (
                repo.live_busy
                or repo.conflict
                or db.scalar(
                    select(Run.id)
                    .where(Run.repository_id == identifier, Run.state.in_(ACTIVE))
                    .limit(1)
                )
            ):
                raise HTTPException(
                    409, "Another operation is active; restore was not queued"
                )
            from datetime import timedelta

            if now() - repo.observed_at > timedelta(seconds=settings.stale_seconds):
                raise HTTPException(503, "Controller observation is stale")
            rows = db.scalars(
                select(Artifact).where(
                    Artifact.repository_id == identifier, Artifact.state != "retired"
                )
            ).all()
            generation = str(uuid.uuid4())
            ids = set(source.payload.get("artifact_ids", []))
            payload = {
                **source.payload,
                "generation": generation,
                "restore_generation": source_id,
                "known": [row.sha256 for row in rows],
                "retire_ids": [row.id for row in rows if row.id not in ids],
            }
            run = Run(
                id=generation,
                repository_id=identifier,
                operation="publish",
                origin="manual",
                actor=identity.subject,
                idempotency_key=key,
                state="requested",
                config_hash=repo.config_hash,
                snapshot=repo.config,
                payload=payload,
            )
            db.add(run)
            db.flush()
            db.add(
                Event(
                    run_id=run.id,
                    state="requested",
                    detail="Restore retained publication",
                )
            )
            db.add(
                Audit(
                    actor=identity.subject,
                    action="publication.restore",
                    repository_id=identifier,
                    result=run.id,
                )
            )
            return {
                "id": run.id,
                "state": run.state,
                "statusUrl": "/api/v1/runs/" + run.id,
            }

    @app.post("/api/v1/repositories/{identifier}/publish", status_code=202)
    def publish(identifier: str, request: Request, identity=Depends(current)):
        if request.headers.get("content-length", "0") != "0" or request.headers.get(
            "transfer-encoding"
        ):
            raise HTTPException(
                422,
                "Publication accepts no body; it publishes all non-retired artifacts",
            )
        key = request.headers.get("idempotency-key", "")
        if not 1 <= len(key) <= 128:
            raise HTTPException(422, "Idempotency-Key required")
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            repo = find_repo(db, identifier, identity, lock=True)
            allowed(repo, identity)
            prior = db.scalar(
                select(Run).where(
                    Run.repository_id == identifier,
                    Run.actor == identity.subject,
                    Run.idempotency_key == key,
                )
            )
            if prior:
                if prior.operation != "publish":
                    raise HTTPException(
                        409, "Idempotency key belongs to another operation"
                    )
                return {
                    "id": prior.id,
                    "state": prior.state,
                    "statusUrl": "/api/v1/runs/" + prior.id,
                }
            from datetime import timedelta

            if now() - repo.observed_at > timedelta(seconds=settings.stale_seconds):
                raise HTTPException(503, "Controller observation is stale")
            if (
                repo.conflict
                or repo.live_busy
                or db.scalar(
                    select(Run.id)
                    .where(Run.repository_id == identifier, Run.state.in_(ACTIVE))
                    .limit(1)
                )
            ):
                raise HTTPException(
                    409,
                    "Another operation is pending/running; publication was not queued",
                )
            rows = db.scalars(
                select(Artifact).where(
                    Artifact.repository_id == identifier, Artifact.state != "retired"
                )
            ).all()
            active = [
                row for row in rows if row.state not in ("retire_requested", "retired")
            ]
            if len(rows) > 5000:
                raise HTTPException(
                    409,
                    "Publication manifest exceeds the supported 5,000 artifact limit",
                )
            generation = str(uuid.uuid4())
            run = Run(
                id=generation,
                repository_id=identifier,
                operation="publish",
                origin="manual",
                actor=identity.subject,
                idempotency_key=key,
                state="requested",
                config_hash=repo.config_hash,
                snapshot=repo.config,
                payload={
                    "generation": generation,
                    "artifacts": [row.sha256 for row in active],
                    "known": [row.sha256 for row in rows],
                    "artifact_ids": [row.id for row in active],
                    "retire_ids": [
                        row.id for row in rows if row.state == "retire_requested"
                    ],
                },
            )
            db.add(run)
            db.flush()
            db.add(Event(run_id=run.id, state="requested", detail="Hosted publication"))
            db.add(
                Audit(
                    actor=identity.subject,
                    action="publication.request",
                    repository_id=identifier,
                    result=run.id,
                )
            )
            return {
                "id": run.id,
                "state": run.state,
                "statusUrl": "/api/v1/runs/" + run.id,
            }
