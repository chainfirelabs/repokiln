import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker

request_context = ContextVar("repokiln_request_id", default=None)


def audit_request_id():
    return request_context.get() or uid()


def now():
    return datetime.now(timezone.utc)


def uid():
    return str(uuid.uuid4())


class Base(DeclarativeBase):
    pass


class Repository(Base):
    __tablename__ = "repositories"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    kind: Mapped[str] = mapped_column(String(10))
    config: Mapped[dict] = mapped_column(JSON)
    config_hash: Mapped[str] = mapped_column(String(64))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_success: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    archived: Mapped[bool] = mapped_column(Boolean, default=False)
    live_busy: Mapped[bool] = mapped_column(Boolean, default=False)
    conflict: Mapped[str | None] = mapped_column(Text)


class Run(Base):
    __tablename__ = "runs"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), index=True
    )
    job_uid: Mapped[str | None] = mapped_column(String(100), unique=True)
    job_name: Mapped[str | None] = mapped_column(String(100))
    origin: Mapped[str] = mapped_column(String(20))
    actor: Mapped[str | None] = mapped_column(String(500))
    idempotency_key: Mapped[str | None] = mapped_column(String(128))
    state: Mapped[str] = mapped_column(String(30), index=True)
    reason: Mapped[str | None] = mapped_column(Text)
    config_hash: Mapped[str] = mapped_column(String(64))
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now, index=True
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    progress: Mapped[dict] = mapped_column(JSON, default=dict)
    operation: Mapped[str] = mapped_column(String(20), default="sync")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    snapshot: Mapped[dict] = mapped_column(JSON, default=dict)
    # Set by the API; the controller (sole Kubernetes token holder) deletes the Job.
    cancel_requested_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True)
    )
    cancel_requested_by: Mapped[str | None] = mapped_column(String(500))
    __table_args__ = (
        UniqueConstraint("repository_id", "actor", "idempotency_key"),
        Index(
            "ix_runs_repository_operation_requested",
            "repository_id",
            "operation",
            "requested_at",
        ),
        Index(
            "ix_runs_repository_state_finished", "repository_id", "state", "finished_at"
        ),
        Index("ix_runs_finished_at", "finished_at"),
    )


class Attempt(Base):
    __tablename__ = "attempts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), index=True
    )
    pod_uid: Mapped[str] = mapped_column(String(100), unique=True)
    pod_name: Mapped[str] = mapped_column(String(100))
    state: Mapped[str] = mapped_column(String(30))
    reason: Mapped[str | None] = mapped_column(Text)
    exit_code: Mapped[int | None] = mapped_column(Integer)
    image: Mapped[str | None] = mapped_column(String(500))
    log_status: Mapped[str] = mapped_column(String(30), default="pending")
    log_cursor: Mapped[str | None] = mapped_column(String(100))
    cursor_count: Mapped[int] = mapped_column(Integer, default=0)
    spool_cursor: Mapped[int] = mapped_column(Integer, default=0)
    spool_receipts: Mapped[dict] = mapped_column(JSON, default=dict)


class LogChunk(Base):
    __tablename__ = "log_chunks"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    attempt_id: Mapped[str] = mapped_column(
        ForeignKey("attempts.id", ondelete="CASCADE"), index=True
    )
    content: Mapped[str] = mapped_column(Text)
    compressed: Mapped[bytes | None] = mapped_column(LargeBinary)
    checksum: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now, index=True
    )


class Event(Base):
    __tablename__ = "run_events"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("runs.id", ondelete="CASCADE"), index=True
    )
    state: Mapped[str] = mapped_column(String(30))
    detail: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class LocalAdministrator(Base):
    __tablename__ = "local_administrator"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(Text)
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=True)
    failed_attempts: Mapped[int] = mapped_column(Integer, default=0)
    locked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class BrowserSession(Base):
    __tablename__ = "browser_sessions"
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    subject: Mapped[str] = mapped_column(String(500))
    name: Mapped[str] = mapped_column(String(200))
    groups: Mapped[list] = mapped_column(JSON)
    csrf: Mapped[str] = mapped_column(String(100))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Audit(Base):
    __tablename__ = "audit_events"
    __table_args__ = (Index("ix_audit_actor_created", "actor", "created_at"),)
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(500))
    action: Mapped[str] = mapped_column(String(50))
    repository_id: Mapped[str | None] = mapped_column(String(36))
    result: Mapped[str] = mapped_column(String(100))
    details: Mapped[dict] = mapped_column(JSON, default=dict, server_default="{}")
    request_id: Mapped[str] = mapped_column(String(36), default=audit_request_id)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now, index=True
    )


class ControllerState(Base):
    __tablename__ = "controller_state"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    coverage_start: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=now
    )
    details: Mapped[dict] = mapped_column(JSON, default=dict)


class StorageSample(Base):
    __tablename__ = "storage_samples"
    __table_args__ = (
        Index(
            "ix_storage_repository_mode_measured",
            "repository_id",
            "mode",
            "measured_at",
        ),
    )
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), index=True
    )
    mode: Mapped[str] = mapped_column(String(20))
    data: Mapped[dict] = mapped_column(JSON)
    measured_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    target_id: Mapped[str | None] = mapped_column(ForeignKey("storage_targets.id"))


def database(url):
    engine = create_engine(url, pool_pre_ping=True, pool_size=5, max_overflow=5)
    return engine, sessionmaker(engine, expire_on_commit=False)


ACTIVE = ("requested", "dispatching", "pending", "running")
TERMINAL = ("succeeded", "failed", "rejected", "deleted", "unknown", "cancelled")


class Credential(Base):
    __tablename__ = "credentials"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(100))
    verifier: Mapped[str] = mapped_column(String(64))
    purpose: Mapped[str] = mapped_column(String(20))
    repositories: Mapped[list] = mapped_column(JSON)
    actor: Mapped[str] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    managed_by: Mapped[str] = mapped_column(
        String(20), default="api", server_default="api"
    )
    bootstrap_owner: Mapped[str | None] = mapped_column(String(36))


class ApiKey(Base):
    """A personal API key: a bearer token acting for its owner with a capped role."""

    __tablename__ = "api_keys"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(100))
    verifier: Mapped[str] = mapped_column(String(64))
    owner: Mapped[str] = mapped_column(String(500), index=True)
    owner_name: Mapped[str] = mapped_column(String(200))
    role: Mapped[str] = mapped_column(String(20))
    # Repository IDs, or ["*"] for every repository, present and future.
    repositories: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Artifact(Base):
    __tablename__ = "artifacts"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), index=True
    )
    sha256: Mapped[str] = mapped_column(String(64))
    name: Mapped[str] = mapped_column(String(200))
    version: Mapped[str] = mapped_column(String(200))
    architecture: Mapped[str] = mapped_column(String(40))
    size: Mapped[int] = mapped_column(BigInteger)
    actor: Mapped[str] = mapped_column(String(500))
    state: Mapped[str] = mapped_column(String(30), default="staged")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    published_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retired_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("repository_id", "name", "version", "architecture"),
        UniqueConstraint("repository_id", "sha256"),
    )


class Snapshot(Base):
    __tablename__ = "repository_snapshots"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), index=True
    )
    config_hash: Mapped[str] = mapped_column(String(64))
    config: Mapped[dict] = mapped_column(JSON)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("repository_id", "config_hash"),)


class Checkpoint(Base):
    __tablename__ = "watch_checkpoints"
    id: Mapped[str] = mapped_column(String(100), primary_key=True)
    resource_version: Mapped[str] = mapped_column(String(100))
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class Incident(Base):
    __tablename__ = "incidents"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), index=True
    )
    category: Mapped[str] = mapped_column(String(50))
    state: Mapped[str] = mapped_column(String(20), default="open")
    detail: Mapped[str] = mapped_column(Text)
    opened_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    delivered_state: Mapped[str | None] = mapped_column(String(20))
    delivery_attempts: Mapped[int] = mapped_column(Integer, default=0)
    retry_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class Installation(Base):
    __tablename__ = "installations"
    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    config: Mapped[dict] = mapped_column(JSON)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    issuer: Mapped[str] = mapped_column(String(500))
    subject: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(200))
    last_login: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    __table_args__ = (UniqueConstraint("issuer", "subject"),)


class StorageTarget(Base):
    __tablename__ = "storage_targets"
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    identity: Mapped[dict] = mapped_column(JSON)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class EndpointObservation(Base):
    __tablename__ = "endpoint_observations"
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), primary_key=True
    )
    status: Mapped[str] = mapped_column(String(50))
    http_status: Mapped[int | None] = mapped_column(Integer)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)


class ReplicationPeer(Base):
    __tablename__ = "replication_peers"
    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=uid)
    name: Mapped[str] = mapped_column(String(100))
    verifier: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    revision: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    slots: Mapped[list] = mapped_column(JSON, default=list)
    reports: Mapped[dict] = mapped_column(JSON, default=dict)
    public_url: Mapped[str] = mapped_column(String(500), default="")
    assignments: Mapped[list] = mapped_column(JSON, default=list)


class ReplicationState(Base):
    __tablename__ = "replication_state"
    repository_id: Mapped[str] = mapped_column(
        ForeignKey("repositories.id"), primary_key=True
    )
    desired: Mapped[dict] = mapped_column(JSON, default=dict)
    applied: Mapped[str | None] = mapped_column(String(36))
    last_error: Mapped[str | None] = mapped_column(Text)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=now)
