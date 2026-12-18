import asyncio
import hashlib
import json
import uuid
import zlib
from collections import Counter
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Security
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.security import HTTPBearer
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select, text, tuple_
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.sessions import SessionMiddleware

from .auth import Authentication, digest
from .db import (
    ACTIVE,
    Attempt,
    Audit,
    BrowserSession,
    ControllerState,
    Event,
    Incident,
    Installation,
    LogChunk,
    Repository,
    Run,
    Snapshot,
    StorageSample,
    database,
    now,
    request_context,
)
from .schemas import (
    IdentityView,
    LogPage,
    RepositoryPage,
    RepositoryView,
    RunDetail,
    RunPage,
    StorageTargetPage,
    TriggerResult,
)
from .settings import Settings


def public(row):
    result = {
        column.name: getattr(row, column.name)
        for column in row.__table__.columns
        if column.name
        not in (
            "idempotency_key",
            "log_cursor",
            "cursor_count",
            "verifier",
            "compressed",
            "bootstrap_owner",
        )
    }
    if isinstance(row, LogChunk) and row.compressed is not None:
        decoder = zlib.decompressobj()
        data = decoder.decompress(row.compressed, 1048577)
        if (
            len(data) > 1048576
            or not decoder.eof
            or hashlib.sha256(data).hexdigest() != row.checksum
        ):
            raise HTTPException(503, "Archived log integrity check failed")
        result["content"] = data.decode("utf-8")
    return result


def create_app(settings=None):
    settings = settings or Settings()
    settings.validate(api=True)
    engine, sessions = database(settings.database_url)
    authentication = Authentication(settings, sessions)

    @asynccontextmanager
    async def lifespan(_app):
        # Persist only safe identity/policy configuration, never provider secrets.
        from .identifiers import installation_id

        identifier = installation_id(settings)
        try:
            from sqlalchemy.dialects.postgresql import insert

            from .local_auth import bootstrap

            bootstrap(settings, sessions)

            with sessions.begin() as db:
                config = {
                    "cluster": settings.cluster,
                    "namespace": settings.namespace,
                    "release": settings.release,
                    "issuer": settings.oidc_issuer,
                    "roleBindings": settings.role_bindings,
                    "oidcEnabled": settings.oidc_enabled,
                    "localAdminEnabled": settings.local_admin_enabled,
                }
                db.execute(
                    insert(Installation)
                    .values(id=identifier, config=config, observed_at=now())
                    .on_conflict_do_update(
                        index_elements=["id"],
                        set_={"config": config, "observed_at": now()},
                    )
                )
        except SQLAlchemyError:
            # Stay alive for health probes; readiness and data requests fail closed.
            pass
        yield
        engine.dispose()

    app = FastAPI(title="repokiln management API", version="0.21.0", lifespan=lifespan)
    app.state.sessions = sessions
    app.state.settings = settings
    app.state.authenticate = authentication.current
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret,
        session_cookie="__Host-repokiln-oidc",
        https_only=True,
        same_site="lax",
        max_age=600,
    )

    counters = Counter()

    @app.middleware("http")
    async def headers(request, call_next):
        identifier = str(uuid.uuid4())
        context = request_context.set(identifier)
        try:
            response = await call_next(request)
        finally:
            request_context.reset(context)
        route = request.scope.get("route")
        counters[(getattr(route, "path", "unmatched"), response.status_code)] += 1
        response.headers["X-Request-ID"] = identifier
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        )
        if request.url.path.startswith(("/api/", "/auth/")):
            response.headers["Cache-Control"] = "no-store"
        return response

    @app.exception_handler(SQLAlchemyError)
    async def database_error(_request, _error):
        return JSONResponse({"detail": "Database unavailable"}, status_code=503)

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, error):
        # Never echo submitted passwords or tokens in validation responses.
        return JSONResponse(
            {
                "detail": [
                    {key: item[key] for key in ("loc", "msg", "type")}
                    for item in error.errors()
                ]
            },
            status_code=422,
        )

    bearer_scheme = HTTPBearer(auto_error=False)

    def current(request: Request, _authorization=Security(bearer_scheme)):
        return app.state.authenticate(request)

    from .capacity import Capacity

    live_capacity = Capacity()
    download_capacity = Capacity(total=8, per_caller=2)

    def stream_slot(identity=Depends(current)):
        with live_capacity.slot(identity.subject):
            yield

    def download_slot(identity=Depends(current)):
        with download_capacity.slot(identity.subject):
            yield

    from .local_auth import register as register_local

    register_local(app, settings, sessions, authentication, current)
    from .deployment_settings import register as register_deployment_settings

    register_deployment_settings(app, settings, sessions, current)
    from .replication import register as register_replication

    register_replication(app, settings, sessions, current)

    def find_repo(db, identifier, identity, *, trigger=False, lock=False):
        query = select(Repository).where(Repository.id == identifier)
        if lock:
            query = query.with_for_update()
        repo = db.scalar(query)
        if repo is None or not identity.allows(repo.key):
            raise HTTPException(404, "Repository not found")
        if trigger and not identity.allows(repo.key, trigger=True):
            raise HTTPException(403, "Operator permission required")
        return repo

    def cancellable(run, repo, identity):
        # Sync runs only: publications promote atomically and replication runs
        # are owned by the replication controller.
        return (
            run.operation == "sync"
            and run.state in ACTIVE
            and run.cancel_requested_at is None
            and identity.allows(repo.key, trigger=True)
        )

    def find_run(db, identifier, identity):
        run = db.get(Run, identifier)
        if run is None:
            raise HTTPException(404, "Run not found")
        find_repo(db, run.repository_id, identity)
        return run

    def repo_summaries(db, repositories):
        from .summaries import summarize

        return summarize(db, repositories, settings, public)

    def repo_summary(db, repo):
        return repo_summaries(db, [repo])[repo.id]

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"status": "ok"}

    @app.get("/metrics", include_in_schema=False)
    def metrics(identity=Depends(current)):
        values = ["# TYPE repokiln_http_requests_total counter"]
        for (route, status), count in sorted(counters.items()):
            values.append(
                "repokiln_http_requests_total{route="
                + json.dumps(route)
                + ',status="'
                + str(status)
                + '"} '
                + str(count)
            )
        return Response("\n".join(values) + "\n", media_type="text/plain")

    @app.get("/readyz", include_in_schema=False)
    def ready():
        with sessions() as db:
            if db.scalar(text("SELECT version_num FROM alembic_version")) != "0008":
                raise HTTPException(503, "Database migration required")
        return {"status": "ok"}

    @app.get("/auth/login", include_in_schema=False)
    async def login(request: Request):
        return await authentication.login(request)

    @app.get("/auth/callback", include_in_schema=False)
    async def callback(request: Request):
        return await authentication.callback(request)

    @app.post("/auth/logout")
    def logout(request: Request, identity=Depends(current)):
        with sessions.begin() as db:
            db.execute(
                delete(BrowserSession).where(
                    BrowserSession.digest
                    == digest(request.cookies.get("__Host-repokiln", ""))
                )
            )
            db.add(Audit(actor=identity.subject, action="logout", result="succeeded"))
        response = Response(status_code=204)
        response.delete_cookie("__Host-repokiln", path="/", secure=True, httponly=True)
        return response

    @app.get("/api/v1/me", response_model=IdentityView)
    def me(identity=Depends(current)):
        return {
            "name": identity.name,
            "roles": sorted(identity.permissions()),
            "csrf": identity.csrf,
            "auth_method": identity.auth_method,
            "must_change_password": identity.must_change_password,
        }

    def permitted(identity):
        keys = set()
        for group in identity.groups:
            keys.update(identity.bindings.get(group, {}).get("repositories", []))
        return True if "*" in keys else Repository.key.in_(keys)

    @app.get("/api/v1/repositories", response_model=RepositoryPage)
    def repositories(
        archived: bool = False,
        category: str | None = Query(None, max_length=80),
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        identity=Depends(current),
        cursor: str | None = Query(None),
    ):
        from .cursors import decode, encode

        filters = {"archived": archived, "category": category}
        with sessions() as db:
            query = select(Repository).where(
                Repository.archived == archived, permitted(identity)
            )
            category_value = func.coalesce(
                Repository.config["category"].as_string(), ""
            )
            categories = list(
                db.scalars(
                    select(category_value)
                    .where(Repository.archived == archived, permitted(identity))
                    .distinct()
                    .order_by(category_value)
                )
            )
            if category is not None:
                query = query.where(category_value == category)
            if cursor and offset:
                raise HTTPException(422, "Use cursor or offset, not both")
            if cursor:
                name, identifier = decode(
                    settings.session_secret,
                    cursor,
                    "repositories",
                    identity.subject,
                    filters,
                )
                query = query.where(
                    tuple_(Repository.name, Repository.id) > (name, identifier)
                )
            rows = db.scalars(
                query.order_by(Repository.name, Repository.id)
                .offset(offset)
                .limit(limit + 1)
            ).all()
            more = len(rows) > limit
            rows = rows[:limit]
            return {
                "items": list(repo_summaries(db, rows).values()),
                "categories": categories,
                "next_offset": offset + limit if more else None,
                "next_cursor": encode(
                    settings.session_secret,
                    "repositories",
                    identity.subject,
                    filters,
                    [rows[-1].name, rows[-1].id],
                )
                if more
                else None,
            }

    @app.get("/api/v1/repositories/{identifier}", response_model=RepositoryView)
    def repository(identifier: str, identity=Depends(current)):
        with sessions() as db:
            result = repo_summary(db, find_repo(db, identifier, identity))
            repo = db.get(Repository, identifier)
            result["can_validate"] = (
                (
                    identity.allows(repo.key, trigger=True)
                    or identity.can_publish(repo.key)
                )
                and repo.config.get("validation", {}).get("enabled", False)
                and not repo.archived
            )
            result["can_publish"] = (
                identity.can_publish(repo.key)
                and repo.config.get("publishing", {}).get("enabled", False)
                and not repo.archived
            )
            result["can_manage_credentials"] = identity.can_manage_credentials(repo.key)
            result["can_trigger"] = (
                identity.allows(result["key"], trigger=True)
                and result["config"]["manualTriggerEnabled"]
                and repo.config.get("mode", "mirror") == "mirror"
                and not result["archived"]
                and not result["conflict"]
            )
            return result

    @app.get("/api/v1/runs", response_model=RunPage)
    def runs(
        repository_id: str | None = None,
        state: str | None = None,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        identity=Depends(current),
        cursor: str | None = Query(None),
    ):
        from .controller import date
        from .cursors import decode, encode

        filters = {"repository": repository_id, "state": state}
        with sessions() as db:
            if repository_id:
                find_repo(db, repository_id, identity)
            allowed = select(Repository.id).where(permitted(identity))
            query = select(Run).where(Run.repository_id.in_(allowed))
            if repository_id:
                query = query.where(Run.repository_id == repository_id)
            if state:
                query = query.where(Run.state == state)
            if cursor and offset:
                raise HTTPException(422, "Use cursor or offset, not both")
            if cursor:
                stamp, identifier = decode(
                    settings.session_secret, cursor, "runs", identity.subject, filters
                )
                query = query.where(
                    tuple_(Run.requested_at, Run.id) < (date(stamp), identifier)
                )
            rows = db.scalars(
                query.order_by(Run.requested_at.desc(), Run.id.desc())
                .offset(offset)
                .limit(limit + 1)
            ).all()
            more = len(rows) > limit
            rows = rows[:limit]
            return {
                "items": [public(row) for row in rows],
                "next_offset": offset + limit if more else None,
                "next_cursor": encode(
                    settings.session_secret,
                    "runs",
                    identity.subject,
                    filters,
                    [rows[-1].requested_at.isoformat(), rows[-1].id],
                )
                if more
                else None,
            }

    @app.get("/api/v1/repositories/{identifier}/runs", response_model=RunPage)
    def repository_runs(
        identifier: str,
        offset: int = Query(0, ge=0),
        limit: int = Query(50, ge=1, le=200),
        identity=Depends(current),
        cursor: str | None = Query(None),
    ):
        return runs(identifier, None, offset, limit, identity, cursor)

    @app.get("/api/v1/runs/{identifier}", response_model=RunDetail)
    def run_detail(identifier: str, identity=Depends(current)):
        with sessions() as db:
            run = find_run(db, identifier, identity)
            repo = db.get(Repository, run.repository_id)
            activity = db.scalar(
                select(func.max(LogChunk.created_at))
                .join(Attempt)
                .where(Attempt.run_id == run.id)
            )
            return {
                "publication_status": (
                    "promoted"
                    if run.state == "succeeded"
                    or run.payload.get("publicationPromoted")
                    else "not_confirmed"
                )
                if run.operation == "publish"
                else None,
                "can_restore": run.operation == "publish"
                and run.state == "succeeded"
                and not repo.archived
                and identity.can_publish(repo.key)
                and repo.config.get("publishing", {}).get("enabled", False),
                "can_cancel": cancellable(run, repo, identity),
                "last_activity": activity,
                **public(run),
                "attempts": [
                    public(a)
                    for a in db.scalars(
                        select(Attempt).where(Attempt.run_id == identifier)
                    ).all()
                ],
            }

    @app.get("/api/v1/runs/{identifier}/events")
    def events(identifier: str, after: int = Query(0, ge=0), identity=Depends(current)):
        with sessions() as db:
            find_run(db, identifier, identity)
            return {
                "items": [
                    public(event)
                    for event in db.scalars(
                        select(Event)
                        .where(Event.run_id == identifier, Event.id > after)
                        .order_by(Event.id)
                        .limit(200)
                    ).all()
                ]
            }

    @app.post(
        "/api/v1/repositories/{identifier}/sync",
        status_code=202,
        response_model=TriggerResult,
    )
    def trigger(
        identifier: str,
        request: Request,
        idempotency_key: str = Header(min_length=1, max_length=128),
        identity=Depends(current),
    ):
        if request.headers.get("content-length", "0") != "0" or request.headers.get(
            "transfer-encoding"
        ):
            raise HTTPException(422, "This endpoint accepts no request body")
        error = None
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            repo = find_repo(db, identifier, identity, trigger=True, lock=True)
            previous = db.scalar(
                select(Run).where(
                    Run.repository_id == repo.id,
                    Run.actor == identity.subject,
                    Run.idempotency_key == idempotency_key,
                )
            )
            if previous:
                return {
                    "id": previous.id,
                    "state": previous.state,
                    "statusUrl": "/api/v1/runs/" + previous.id,
                }
            if repo.config.get("mode", "mirror") == "hosted":
                raise HTTPException(
                    409, "Use the publication endpoint for hosted repositories"
                )
            if repo.archived or not repo.config["manualTriggerEnabled"]:
                raise HTTPException(403, "Manual triggering disabled")
            active = db.scalar(
                select(Run)
                .where(Run.repository_id == repo.id, Run.state.in_(ACTIVE))
                .limit(1)
            )
            if active or repo.live_busy:
                error = (
                    409,
                    {
                        "reason": "A sync is already pending or running; request was not queued",
                        "runId": active.id if active else None,
                    },
                )
            elif repo.conflict:
                error = (409, {"reason": repo.conflict})
            elif now() - repo.observed_at > timedelta(seconds=settings.stale_seconds):
                error = (
                    503,
                    {
                        "reason": "Controller observation is stale; sync activity cannot be established"
                    },
                )
            if error:
                db.add(
                    Audit(
                        actor=identity.subject,
                        action="trigger",
                        repository_id=repo.id,
                        result="rejected",
                    )
                )
            else:
                run = Run(
                    repository_id=repo.id,
                    origin="manual",
                    actor=identity.subject,
                    idempotency_key=idempotency_key,
                    state="requested",
                    config_hash=repo.config_hash,
                    snapshot=repo.config,
                )
                db.add(run)
                db.flush()
                db.add(Event(run_id=run.id, state="requested"))
                db.add(
                    Audit(
                        actor=identity.subject,
                        action="trigger",
                        repository_id=repo.id,
                        result="accepted",
                    )
                )
                result = {
                    "id": run.id,
                    "state": run.state,
                    "statusUrl": "/api/v1/runs/" + run.id,
                }
        if error:
            raise HTTPException(*error)
        return result

    @app.post(
        "/api/v1/runs/{identifier}/cancel",
        status_code=202,
        response_model=TriggerResult,
    )
    def cancel(identifier: str, request: Request, identity=Depends(current)):
        if request.headers.get("content-length", "0") != "0" or request.headers.get(
            "transfer-encoding"
        ):
            raise HTTPException(422, "This endpoint accepts no request body")
        with sessions.begin() as db:
            from .limits import mutation

            mutation(db, identity.subject)
            run = db.scalar(select(Run).where(Run.id == identifier).with_for_update())
            if run is None:
                raise HTTPException(404, "Run not found")
            repo = find_repo(db, run.repository_id, identity, trigger=True)
            result = {
                "id": run.id,
                "state": run.state,
                "statusUrl": "/api/v1/runs/" + run.id,
            }
            if run.cancel_requested_at is not None:
                return result  # Repeat requests are harmless and idempotent.
            if run.operation != "sync":
                raise HTTPException(409, "Only sync runs can be cancelled")
            if run.state not in ACTIVE:
                raise HTTPException(409, "Run is no longer active")
            run.cancel_requested_at = now()
            run.cancel_requested_by = identity.subject
            db.add(
                Event(
                    run_id=run.id,
                    state="cancel_requested",
                    detail="Cancellation requested by " + identity.name,
                )
            )
            db.add(
                Audit(
                    actor=identity.subject,
                    action="cancel",
                    repository_id=repo.id,
                    result="accepted",
                )
            )
        return result

    def read_logs(identifier, identity, after, attempt=None):
        with sessions() as db:
            find_run(db, identifier, identity)
            query = (
                select(LogChunk)
                .join(Attempt)
                .where(Attempt.run_id == identifier, LogChunk.id > after)
            )
            if attempt:
                query = query.where(Attempt.id == attempt)
            result, size = [], 0
            for chunk in db.scalars(query.order_by(LogChunk.id).limit(100)):
                item = public(chunk)
                length = len(item["content"].encode())
                if result and size + length > 1048576:
                    break
                result.append(item)
                size += length
            return result

    def tail_cursor(identifier, count):
        """Cursor just before the run's last `count` log chunks (0 if fewer)."""
        with sessions() as db:
            ids = (
                select(LogChunk.id)
                .join(Attempt)
                .where(Attempt.run_id == identifier)
                .order_by(LogChunk.id.desc())
                .limit(count)
                .subquery()
            )
            oldest = db.scalar(select(func.min(ids.c.id)))
            return oldest - 1 if oldest else 0

    @app.get("/api/v1/runs/{identifier}/logs", response_model=LogPage)
    def logs(
        identifier: str,
        after: int = Query(0, ge=0),
        attempt: str | None = None,
        identity=Depends(current),
    ):
        return {"items": read_logs(identifier, identity, after, attempt)}

    @app.get("/api/v1/runs/{identifier}/logs/stream")
    async def log_stream(
        identifier: str,
        request: Request,
        after: int = Query(0, ge=0),
        tail: int = Query(0, ge=0, le=1000),
        last_event_id: str | None = Header(None),
        identity=Depends(current),
        _slot=Depends(stream_slot),
    ):
        if last_event_id:
            try:
                after = max(after, int(last_event_id))
            except ValueError:
                raise HTTPException(422, "Invalid Last-Event-ID") from None
        await asyncio.to_thread(read_logs, identifier, identity, after)
        if tail and not after:
            # Opening a live run: start at the last `tail` chunks instead of
            # replaying the whole history. Reconnects resume via Last-Event-ID.
            after = await asyncio.to_thread(tail_cursor, identifier, tail)

        async def stream():
            cursor = after
            # Bound connections so expiry and group changes are rechecked on reconnect.
            deadline = asyncio.get_running_loop().time() + 60
            while asyncio.get_running_loop().time() < deadline:
                if await request.is_disconnected():
                    break
                try:
                    refreshed = await asyncio.to_thread(current, request)
                    chunks = await asyncio.to_thread(
                        read_logs, identifier, refreshed, cursor
                    )
                except HTTPException:
                    yield "event: authentication_required\ndata: {}\n\n"
                    return
                except SQLAlchemyError:
                    yield "event: unavailable\ndata: {}\n\n"
                    return
                for chunk in chunks:
                    cursor = chunk["id"]
                    yield f"id: {cursor}\ndata: {json.dumps(jsonable_encoder(chunk))}\n\n"
                if chunks:
                    continue  # Still behind: send the next page without waiting.
                yield ": heartbeat\n\n"
                await asyncio.sleep(1)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no", "Cache-Control": "no-store"},
        )

    @app.get("/api/v1/runs/{identifier}/logs/download")
    def download(
        identifier: str, identity=Depends(current), _slot=Depends(download_slot)
    ):
        read_logs(identifier, identity, 0)

        def stream():
            cursor = 0
            while chunks := read_logs(identifier, identity, cursor):
                for chunk in chunks:
                    cursor = chunk["id"]
                    yield chunk["content"]

        return StreamingResponse(
            stream(),
            media_type="text/plain",
            headers={"Content-Disposition": 'attachment; filename="sync.log"'},
        )

    @app.get("/api/v1/repositories/{identifier}/storage")
    def storage(identifier: str, identity=Depends(current)):
        with sessions() as db:
            return repo_summary(db, find_repo(db, identifier, identity))["storage"]

    @app.get("/api/v1/repositories/{identifier}/storage/history")
    def storage_history(
        identifier: str,
        limit: int = Query(100, ge=1, le=500),
        mode: Literal["capacity", "usage"] | None = None,
        identity=Depends(current),
    ):
        with sessions() as db:
            find_repo(db, identifier, identity)
            query = select(StorageSample).where(
                StorageSample.repository_id == identifier
            )
            if mode:
                query = query.where(StorageSample.mode == mode)
            return {
                "items": [
                    public(sample)
                    for sample in db.scalars(
                        query.order_by(StorageSample.measured_at.desc()).limit(limit)
                    ).all()
                ]
            }

    @app.get("/api/v1/storage-targets", response_model=StorageTargetPage)
    def storage_targets(identity=Depends(current)):
        from .summaries import storage_rows, storage_view

        targets = {}
        with sessions() as db:
            repositories = db.scalars(
                select(Repository).where(
                    Repository.archived.is_(False), permitted(identity)
                )
            ).all()
            storage_samples = storage_rows(db, [repo.id for repo in repositories])
            for repo in repositories:
                if not identity.allows(repo.key):
                    continue
                storage = repo.config["storage"]
                from .storage import target_id

                identifier = target_id(repo, settings.namespace)
                target = targets.setdefault(
                    identifier,
                    {
                        "id": identifier,
                        "type": storage["type"],
                        "repositories": [],
                        "capacity": None,
                        "identity_scope": "configured_export_or_claim",
                        "independent_capacity_verified": False,
                    },
                )
                samples = storage_view(repo, storage_samples, public)
                target["repositories"].append(
                    {"id": repo.id, "name": repo.name, "usage": samples.get("usage")}
                )
                sample = samples.get("capacity") or samples.get("usage")
                if sample and (
                    not target["capacity"]
                    or sample["measured_at"] > target["capacity"]["measured_at"]
                ):
                    target["capacity"] = sample
        return {
            "items": list(targets.values()),
            "warning": "Separate exports/claims can still share underlying capacity; do not sum totals",
        }

    @app.get("/api/v1/repositories/{identifier}/access")
    def access(identifier: str, identity=Depends(current)):
        with sessions() as db:
            repo = find_repo(db, identifier, identity)
            policy = repo.config.get("access", {})
            return {
                "enabled": policy.get("enabled", False),
                "mode": policy.get("mode", "basic"),
                "desired": "credentials_required"
                if policy.get("enabled")
                else "unrestricted",
                "enforcement": "unknown"
                if now() - repo.observed_at > timedelta(seconds=settings.stale_seconds)
                else "configured_not_externally_verified",
                "observed_at": repo.observed_at,
            }

    @app.get("/api/v1/repositories/{identifier}/revisions")
    def revisions(identifier: str, identity=Depends(current)):
        with sessions() as db:
            find_repo(db, identifier, identity)
            return {
                "items": [
                    public(row)
                    for row in db.scalars(
                        select(Snapshot)
                        .where(Snapshot.repository_id == identifier)
                        .order_by(Snapshot.observed_at.desc())
                        .limit(100)
                    ).all()
                ]
            }

    @app.get("/api/v1/incidents")
    def incidents(identity=Depends(current)):
        with sessions() as db:
            allowed = [
                repo.id
                for repo in db.scalars(select(Repository)).all()
                if identity.allows(repo.key)
            ]
            return {
                "items": [
                    public(row)
                    for row in db.scalars(
                        select(Incident)
                        .where(Incident.repository_id.in_(allowed))
                        .order_by(Incident.opened_at.desc())
                        .limit(200)
                    ).all()
                ]
            }

    @app.get("/api/v1/storage-targets/{identifier}/history")
    def target_history(
        identifier: str,
        limit: int = Query(100, ge=1, le=500),
        identity=Depends(current),
    ):
        target = next(
            (
                target
                for target in storage_targets(identity)["items"]
                if target["id"] == identifier
            ),
            None,
        )
        if not target:
            raise HTTPException(404, "Storage target not found")
        with sessions() as db:
            ids = [repo["id"] for repo in target["repositories"]]
            return {
                "items": [
                    public(sample)
                    for sample in db.scalars(
                        select(StorageSample)
                        .where(
                            StorageSample.repository_id.in_(ids),
                            StorageSample.target_id == identifier,
                        )
                        .order_by(StorageSample.measured_at.desc())
                        .limit(limit)
                    ).all()
                ]
            }

    @app.get("/api/v1/updates/stream")
    async def updates(
        request: Request, identity=Depends(current), _slot=Depends(stream_slot)
    ):
        async def stream():
            previous = None
            for _ in range(30):
                if await request.is_disconnected():
                    return
                try:
                    refreshed = await asyncio.to_thread(current, request)
                except HTTPException:
                    yield "event: authentication_required\ndata: {}\n\n"
                    return
                snapshot = await asyncio.to_thread(
                    repositories,
                    archived=False,
                    category=None,
                    offset=0,
                    limit=200,
                    identity=refreshed,
                    cursor=None,
                )
                payload = json.dumps(jsonable_encoder(snapshot))
                if payload != previous:
                    yield "data: " + payload + "\n\n"
                    previous = payload
                else:
                    yield ": heartbeat\n\n"
                await asyncio.sleep(2)

        return StreamingResponse(
            stream(),
            media_type="text/event-stream",
            headers={"X-Accel-Buffering": "no"},
        )

    @app.get("/api/v1/audit")
    def audit(after: int = Query(0, ge=0), identity=Depends(current)):
        if not any(
            rule.get("role") == "administrator" and "*" in rule.get("repositories", [])
            for group, rule in identity.bindings.items()
            if group in identity.groups
        ):
            raise HTTPException(403, "Global administrator permission required")
        with sessions() as db:
            return {
                "items": [
                    public(row)
                    for row in db.scalars(
                        select(Audit)
                        .where(Audit.id > after)
                        .order_by(Audit.id)
                        .limit(100)
                    ).all()
                ]
            }

    @app.get("/api/v1/controller")
    def controller_health(identity=Depends(current)):
        with sessions() as db:
            row = db.get(ControllerState, "observer")
            return {
                "observed_at": row.observed_at if row else None,
                "coverage_start": row.coverage_start if row else None,
                "components": row.details if row else {},
                "stale": not row
                or now() - row.observed_at > timedelta(seconds=settings.stale_seconds),
            }

    from .validation import register as register_validation

    register_validation(app, sessions, settings, current, find_repo)

    from .hosted import register as register_hosted

    register_hosted(app, sessions, settings, current, find_repo)

    from .credentials import register as register_credentials

    register_credentials(app, sessions, current, find_repo)
    from .api_keys import register as register_api_keys

    register_api_keys(app, sessions, current, find_repo)

    static = Path(__file__).parent / "static"
    if static.exists():
        app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

        @app.get("/", include_in_schema=False)
        def index():
            return FileResponse(static / "index.html")

    return app
