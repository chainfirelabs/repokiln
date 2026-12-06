import json
import os
import uuid
from dataclasses import dataclass, field


@dataclass
class Settings:
    database_url: str = field(
        default_factory=lambda: os.environ.get("DATABASE_URL", "")
    )
    public_url: str = field(
        default_factory=lambda: os.environ.get("PUBLIC_URL", "").rstrip("/")
    )
    oidc_enabled: bool = field(
        default_factory=lambda: os.environ.get("OIDC_ENABLED", "false") == "true"
    )
    local_admin_enabled: bool = field(
        default_factory=lambda: os.environ.get("LOCAL_ADMIN_ENABLED", "true") == "true"
    )
    local_admin_allow_insecure_bootstrap_password: bool = field(
        default_factory=lambda: (
            os.environ.get("LOCAL_ADMIN_ALLOW_INSECURE_BOOTSTRAP_PASSWORD", "false")
            == "true"
        )
    )
    local_admin_username: str = field(
        default_factory=lambda: os.environ.get("LOCAL_ADMIN_USERNAME", "admin")
    )
    local_admin_password: str = field(
        default_factory=lambda: os.environ.get("LOCAL_ADMIN_PASSWORD", ""), repr=False
    )
    oidc_issuer: str = field(default_factory=lambda: os.environ.get("OIDC_ISSUER", ""))
    oidc_client_id: str = field(
        default_factory=lambda: os.environ.get("OIDC_CLIENT_ID", "")
    )
    oidc_client_secret: str = field(
        default_factory=lambda: os.environ.get("OIDC_CLIENT_SECRET", "")
    )
    oidc_audience: str = field(
        default_factory=lambda: os.environ.get("OIDC_AUDIENCE", "")
    )
    session_secret: str = field(
        default_factory=lambda: os.environ.get("SESSION_SECRET", "")
    )
    role_bindings: dict = field(
        default_factory=lambda: json.loads(os.environ.get("ROLE_BINDINGS", "{}"))
    )
    namespace: str = field(
        default_factory=lambda: os.environ.get("MANAGED_NAMESPACE", "repokiln")
    )
    release: str = field(
        default_factory=lambda: os.environ.get("MANAGED_RELEASE", "repokiln")
    )
    cluster: str = field(default_factory=lambda: os.environ.get("CLUSTER_ID", "local"))
    stable_installation_id: str = field(
        default_factory=lambda: os.environ.get("INSTALLATION_ID", "")
    )
    stable_repository_ids: dict[str, str] = field(
        default_factory=lambda: json.loads(os.environ.get("REPOSITORY_IDS", "{}"))
    )
    deployment_settings_path: str = field(
        default_factory=lambda: os.environ.get("DEPLOYMENT_SETTINGS_PATH", "")
    )
    spool_callers: str = field(
        default_factory=lambda: os.environ.get("SPOOL_CALLERS", "/spool-callers")
    )
    download_callers: str = field(
        default_factory=lambda: os.environ.get("DOWNLOAD_CALLERS", "/auth-callers")
    )
    intake_callers: str = field(
        default_factory=lambda: os.environ.get("INTAKE_CALLERS", "/intake-callers")
    )
    public_health_checks: bool = field(
        default_factory=lambda: (
            os.environ.get("PUBLIC_HEALTH_CHECKS", "false") == "true"
        )
    )
    notification_url: str = field(
        default_factory=lambda: os.environ.get("NOTIFICATION_URL", "")
    )
    notification_token: str = field(
        default_factory=lambda: os.environ.get("NOTIFICATION_TOKEN", "")
    )
    stalled_minutes: int = field(
        default_factory=lambda: int(os.environ.get("STALLED_MINUTES", "60"))
    )
    low_space_percent: int = field(
        default_factory=lambda: int(os.environ.get("LOW_SPACE_PERCENT", "15"))
    )
    poll_seconds: int = 5
    stale_seconds: int = 30
    session_seconds: int = 3600
    trusted_proxy_cidrs: list[str] = field(
        default_factory=lambda: json.loads(os.environ.get("TRUSTED_PROXY_CIDRS", "[]"))
    )
    log_days: int = field(
        default_factory=lambda: int(os.environ.get("LOG_RETENTION_DAYS", "30"))
    )
    history_days: int = field(
        default_factory=lambda: int(os.environ.get("HISTORY_RETENTION_DAYS", "90"))
    )
    audit_days: int = field(
        default_factory=lambda: int(os.environ.get("AUDIT_RETENTION_DAYS", "180"))
    )

    replication_role: str = field(
        default_factory=lambda: os.environ.get("REPLICATION_ROLE", "standalone")
    )
    replication_primary: str = field(
        default_factory=lambda: os.environ.get("REPLICATION_PRIMARY_URL", "").rstrip(
            "/"
        )
    )
    replication_peer: str = field(
        default_factory=lambda: os.environ.get("REPLICATION_PEER_ID", "")
    )
    replication_token: str = field(
        default_factory=lambda: os.environ.get("REPLICATION_TOKEN", ""), repr=False
    )
    replication_ca: str = field(
        default_factory=lambda: os.environ.get("REPLICATION_CA", "")
    )
    replication_callers: str = field(
        default_factory=lambda: os.environ.get(
            "REPLICATION_CALLERS", "/replication-callers"
        )
    )

    replication_concurrency: int = field(
        default_factory=lambda: int(os.environ.get("REPLICATION_CONCURRENCY", "2"))
    )

    def validate_identities(self):
        if not isinstance(self.stable_repository_ids, dict):
            raise ValueError("Repository identities must be a key-to-UUID mapping")
        identifiers = list(self.stable_repository_ids.values())
        if self.stable_installation_id:
            identifiers.append(self.stable_installation_id)
        try:
            if any(not isinstance(value, str) or str(uuid.UUID(value)) != value for value in identifiers):
                raise ValueError()
        except (ValueError, AttributeError):
            raise ValueError("Pinned identities must be canonical UUIDs") from None
        if len(set(self.stable_repository_ids.values())) != len(self.stable_repository_ids):
            raise ValueError("Pinned repository identities must be unique")
    def validate(self, *, api=False):
        self.validate_identities()
        if not 1 <= self.replication_concurrency <= 16:
            raise ValueError("Replication concurrency must be between 1 and 16")
        if self.replication_role not in ("standalone", "primary", "replica"):
            raise ValueError("Invalid replication role")
        if self.replication_role == "replica":
            from urllib.parse import urlsplit

            url = urlsplit(self.replication_primary)
            if (
                url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or url.query
                or url.fragment
                or url.path not in ("", "/")
            ):
                raise ValueError("Replication primary must be an HTTPS origin")
            if not self.replication_peer or (
                not api and len(self.replication_token) < 32
            ):
                raise ValueError("Replica requires a peer identity and Secret token")
        if not self.database_url.startswith("postgresql+psycopg://"):
            raise ValueError("DATABASE_URL must use postgresql+psycopg://")
        if min(self.log_days, self.history_days, self.audit_days) < 1:
            raise ValueError("Retention periods must be positive")
        if api:
            import ipaddress

            for cidr in self.trusted_proxy_cidrs:
                ipaddress.ip_network(cidr)
            if not self.public_url.startswith("https://"):
                raise ValueError("PUBLIC_URL must use HTTPS")
            if len(self.session_secret) < 32:
                raise ValueError("SESSION_SECRET must contain at least 32 characters")
            if not self.local_admin_enabled and not self.oidc_enabled:
                raise ValueError("Enable local administrator login or OIDC")
            if self.local_admin_enabled:
                import re

                if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", self.local_admin_username):
                    raise ValueError("Invalid local administrator username")
                minimum = (
                    1 if self.local_admin_allow_insecure_bootstrap_password else 16
                )
                if not minimum <= len(self.local_admin_password) <= 1024:
                    raise ValueError(
                        f"LOCAL_ADMIN_PASSWORD must contain {minimum}–1024 characters for initial bootstrap"
                    )
            if self.oidc_enabled:
                if not self.oidc_issuer.startswith("https://"):
                    raise ValueError("OIDC_ISSUER must use HTTPS")
                if (
                    not self.oidc_client_id
                    or not self.oidc_client_secret
                    or not self.role_bindings
                ):
                    raise ValueError(
                        "Enabled OIDC requires client credentials and role mappings"
                    )
        for binding in self.role_bindings.values():
            if binding.get("role") not in (
                "viewer",
                "operator",
                "administrator",
                "publisher",
            ) or not binding.get("repositories"):
                raise ValueError(
                    "Each role binding requires a valid role and repository allowlist"
                )
