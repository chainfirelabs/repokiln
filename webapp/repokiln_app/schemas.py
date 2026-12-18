from datetime import datetime
from typing import Any, Literal
from pydantic import BaseModel


class AccessPolicy(BaseModel):
    enabled: bool = False
    mode: Literal["basic", "managedTokens"] = "basic"


class PublishingPolicy(BaseModel):
    enabled: bool = False
    maxUploadBytes: int = 536870912


class CredentialBootstrapPolicy(BaseModel):
    enabled: bool = False
    revision: str = ""


class CatalogEntry(BaseModel):
    category: str = ""
    id: str
    name: str
    type: str
    cronJob: str
    url: str
    schedule: str
    timeZone: str
    suspend: bool
    manualTriggerEnabled: bool
    storage: dict[str, Any]
    retention: dict[str, Any]
    configHash: str
    chartVersion: str
    workerImage: str
    staleAfterHours: int = 24
    mode: Literal["mirror", "hosted", "replica"] = "mirror"
    access: AccessPolicy = AccessPolicy()
    publishing: PublishingPolicy = PublishingPolicy()
    bootstrap: CredentialBootstrapPolicy = CredentialBootstrapPolicy()


class RunView(BaseModel):
    id: str
    repository_id: str
    job_uid: str | None
    job_name: str | None
    origin: str
    actor: str | None
    state: str
    reason: str | None
    config_hash: str
    requested_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    progress: dict[str, Any]
    operation: str = "sync"
    snapshot: dict[str, Any] = {}
    cancel_requested_at: datetime | None = None
    cancel_requested_by: str | None = None


class AttemptView(BaseModel):
    id: str
    run_id: str
    pod_uid: str
    pod_name: str
    state: str
    reason: str | None
    exit_code: int | None
    image: str | None
    log_status: str


class RunDetail(RunView):
    attempts: list[AttemptView]
    publication_status: str | None = None
    can_restore: bool = False
    can_cancel: bool = False
    last_activity: datetime | None = None


class SampleView(BaseModel):
    id: str
    repository_id: str
    mode: str
    data: dict[str, Any]
    measured_at: datetime


class StorageRepositoryView(BaseModel):
    id: str
    name: str
    usage: SampleView | None = None


class StorageTargetView(BaseModel):
    id: str
    type: str
    repositories: list[StorageRepositoryView]
    capacity: SampleView | None = None
    identity_scope: str
    independent_capacity_verified: bool


class StorageTargetPage(BaseModel):
    items: list[StorageTargetView]
    warning: str


class RepositoryView(BaseModel):
    category: str = ""
    id: str
    key: str
    name: str
    kind: str
    config: CatalogEntry
    config_hash: str
    observed_at: datetime
    last_success: datetime | None
    archived: bool
    live_busy: bool
    conflict: str | None
    observation_stale: bool
    active_run: RunView | None
    latest_run: RunView | None
    content_status: str
    publication_consistency: str
    http_health: str
    http_observed_at: datetime | None = None
    storage: dict[str, SampleView]
    can_trigger: bool = False
    can_validate: bool = False
    validation: RunView | None = None
    can_publish: bool = False
    can_manage_credentials: bool = False
    configuration_pending: bool = True


class RepositoryPage(BaseModel):
    categories: list[str] = []
    items: list[RepositoryView]
    next_offset: int | None
    next_cursor: str | None = None


class RunPage(BaseModel):
    items: list[RunView]
    next_offset: int | None
    next_cursor: str | None = None


class LogView(BaseModel):
    id: int
    attempt_id: str
    content: str
    created_at: datetime


class LogPage(BaseModel):
    items: list[LogView]


class TriggerResult(BaseModel):
    id: str
    state: str
    statusUrl: str


class IdentityView(BaseModel):
    auth_method: str = "oidc"
    must_change_password: bool = False
    name: str
    roles: list[str]
    csrf: str | None


class CredentialView(BaseModel):
    managed_by: str = "api"
    id: str
    name: str
    purpose: str
    repositories: list[str]
    actor: str
    created_at: datetime
    expires_at: datetime
    revoked_at: datetime | None


class CredentialCreated(CredentialView):
    username: str
    secret: str
    bearerToken: str | None = None


class CredentialPage(BaseModel):
    items: list[CredentialView]


class ApiKeyView(BaseModel):
    id: str
    name: str
    owner: str
    owner_name: str
    role: str
    repositories: list[str]
    created_at: datetime
    expires_at: datetime | None
    revoked_at: datetime | None
    last_used_at: datetime | None


class ApiKeyCreated(ApiKeyView):
    token: str


class ApiKeyPage(BaseModel):
    items: list[ApiKeyView]


class ArtifactView(BaseModel):
    id: str
    repository_id: str
    sha256: str
    name: str
    version: str
    architecture: str
    size: int
    actor: str
    state: str
    created_at: datetime
    published_at: datetime | None
    retired_at: datetime | None


class ArtifactPage(BaseModel):
    items: list[ArtifactView]
    next_cursor: str | None = None


class DeploymentSettingField(BaseModel):
    key: str
    label: str
    value: str | int | bool | None


class DeploymentSettingSection(BaseModel):
    id: str
    title: str
    description: str = ""
    repository_id: str | None = None
    fields: list[DeploymentSettingField]


class DeploymentSettingsView(BaseModel):
    managed_by: str = "Helm / GitOps"
    deployment_metadata_available: bool
    sections: list[DeploymentSettingSection]
