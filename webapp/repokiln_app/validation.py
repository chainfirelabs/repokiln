from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from datetime import timedelta
from .db import ACTIVE, Audit, Event, Run, now


def register(app, sessions, settings, current, find_repo):
    @app.post("/api/v1/repositories/{identifier}/validate", status_code=202)
    def validate(identifier: str, request: Request, identity=Depends(current)):
        if request.headers.get("content-length", "0") != "0":
            raise HTTPException(422, "Validation accepts no body")
        key = request.headers.get("idempotency-key", "")
        if not 1 <= len(key) <= 128:
            raise HTTPException(422, "Idempotency-Key required")
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            repo = find_repo(db, identifier, identity, lock=True)
            if not (
                identity.allows(repo.key, trigger=True)
                or identity.can_publish(repo.key)
            ):
                raise HTTPException(403, "Operator or publisher permission required")
            if repo.archived or not repo.config.get("validation", {}).get("enabled"):
                raise HTTPException(403, "Validation is disabled")
            prior = db.scalar(
                select(Run).where(
                    Run.repository_id == identifier,
                    Run.actor == identity.subject,
                    Run.idempotency_key == key,
                )
            )
            if prior:
                if prior.operation != "validate":
                    raise HTTPException(
                        409, "Idempotency key belongs to another operation"
                    )
                return {
                    "id": prior.id,
                    "state": prior.state,
                    "statusUrl": "/api/v1/runs/" + prior.id,
                }
            if now() - repo.observed_at > timedelta(seconds=settings.stale_seconds):
                raise HTTPException(503, "Controller observations are stale")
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
                    409, "Another operation is active; validation was not queued"
                )
            run = Run(
                repository_id=identifier,
                operation="validate",
                origin="manual",
                actor=identity.subject,
                idempotency_key=key,
                state="requested",
                config_hash=repo.config_hash,
                snapshot=repo.config,
            )
            db.add(run)
            db.flush()
            db.add(
                Event(
                    run_id=run.id,
                    state="requested",
                    detail="Read-only metadata validation",
                )
            )
            db.add(
                Audit(
                    actor=identity.subject,
                    action="validation.request",
                    repository_id=identifier,
                    result=run.id,
                )
            )
            return {
                "id": run.id,
                "state": run.state,
                "statusUrl": "/api/v1/runs/" + run.id,
            }
