"""Read-only, allowlisted deployment metadata. Never load credential Secrets."""

import json
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from fastapi import Depends, HTTPException
from sqlalchemy import select

from .db import Repository
from .redaction import redact
from .schemas import DeploymentSettingsView


def public_url(value, *, origin_only=False):
    if not value:
        return None
    try:
        parts = urlsplit(value)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError()
        host = parts.hostname
        if ":" in host:
            host = "[" + host + "]"
        if parts.port:
            host += ":" + str(parts.port)
        return urlunsplit(
            (parts.scheme, host, "" if origin_only else parts.path, "", "")
        )
    except (ValueError, TypeError):
        return "Configured (address hidden)"


def register(app, settings, sessions, current):
    @app.get("/api/v1/settings", response_model=DeploymentSettingsView)
    def deployment_settings(identity=Depends(current)):
        document = {}
        if settings.deployment_settings_path:
            try:
                path = Path(settings.deployment_settings_path)
                if path.stat().st_size > 262144:
                    raise ValueError()
                document = json.loads(path.read_text())
                if not isinstance(document, dict):
                    raise ValueError()
            except (OSError, ValueError):
                raise HTTPException(503, "Deployment metadata is unavailable") from None
        sections = []

        def section(identifier, title, description="", repository_id=None):
            value = {
                "id": identifier,
                "title": title,
                "description": description,
                "repository_id": repository_id,
                "fields": [],
            }
            sections.append(value)
            return value["fields"]

        def field(group, key, label, value):
            if isinstance(value, list):
                value = ", ".join(
                    str(item) for item in value if isinstance(item, (str, int))
                )
            if isinstance(value, float):
                value = str(value)
            if not isinstance(value, (str, int, bool, type(None))):
                value = None
            group.append(
                {
                    "key": key,
                    "label": label,
                    "value": redact(value) if isinstance(value, str) else value,
                }
            )

        def resources(group, prefix, values):
            for category in ("requests", "limits"):
                for resource in ("cpu", "memory"):
                    field(
                        group,
                        prefix + "." + category + "." + resource,
                        category.capitalize() + " " + resource.upper()
                        if resource == "cpu"
                        else category.capitalize() + " memory",
                        values.get(category, {}).get(resource),
                    )

        def ingress(group, values):
            for key, label in (
                ("enabled", "Ingress enabled"),
                ("className", "Ingress class"),
                ("host", "Ingress hostname"),
                ("entrypoints", "Traefik entrypoints"),
                ("tlsEnabled", "Ingress TLS"),
            ):
                field(group, "ingress." + key, label, values.get(key))
            if "path" in values:
                field(group, "ingress.path", "Ingress path", values.get("path"))

        group = section(
            "jobs",
            "Job cleanup",
            "Kubernetes Job/pod lifetimes after completion; database history and archived logs have separate retention.",
        )
        for key, label in (
            ("measurementTTLSeconds", "Measurement cleanup (seconds)"),
            ("syncTTLSeconds", "Sync/replication cleanup (seconds)"),
            ("maintenanceTTLSeconds", "Maintenance cleanup (seconds)"),
        ):
            field(group, "jobs." + key, label, document.get("jobs", {}).get(key))

        group = section(
            "replication",
            "Replication",
            "Connection settings are managed by Helm. Assignments are managed on the primary.",
        )
        field(group, "replication.role", "Installation role", settings.replication_role)
        field(
            group,
            "replication.maxConcurrent",
            "Concurrent replication Jobs",
            settings.replication_concurrency,
        )
        field(
            group,
            "replication.primaryURL",
            "Primary API origin",
            public_url(settings.replication_primary),
        )
        field(
            group,
            "replication.peerID",
            "Peer identity",
            settings.replication_peer or None,
        )
        field(
            group,
            "replication.customCA",
            "Custom peer CA configured",
            bool(settings.replication_ca),
        )

        images = document.get("images", {})
        management = document.get("management", {})
        group = section(
            "deployment",
            "Deployment",
            "These values are managed by the Helm release. Change them in Helm values or GitOps.",
        )
        for key, label, value in (
            ("namespace", "Namespace", settings.namespace),
            ("release", "Helm release", settings.release),
            ("clusterID", "Cluster ID", settings.cluster),
            ("identity.installationID", "Pinned installation identity", settings.stable_installation_id or None),
            ("identity.repositoryIDs", "Pinned repository identities", settings.stable_repository_ids),
            ("chartVersion", "Chart version", document.get("chartVersion")),
            ("publicURL", "Management URL", public_url(settings.public_url)),
            ("images.management", "Management image", images.get("management")),
            ("images.worker", "Sync worker image", images.get("worker")),
            ("images.web", "Repository web image", images.get("web")),
            (
                "databaseSecret",
                "Database credential Secret",
                management.get("databaseSecret"),
            ),
            (
                "migrationSecret",
                "Migration credential Secret",
                management.get("migrationSecret"),
            ),
        ):
            field(group, key, label, value)
        ingress(group, management.get("ingress", {}))

        proxy = document.get("proxy", {})
        secret = proxy.get("existingSecret")
        configured = bool(secret or proxy.get("httpProxy") or proxy.get("httpsProxy"))
        group = section(
            "proxy",
            "Sync proxy",
            "Global proxy settings apply to repository sync Jobs. The management API, controller and package web servers do not inherit this proxy. Secret-backed addresses and credentials are not loaded here.",
        )
        field(
            group, "proxy.enabled", "Proxy configured", configured if document else None
        )
        field(
            group,
            "proxy.source",
            "Proxy source",
            "Kubernetes Secret"
            if secret
            else (
                "Helm values"
                if configured
                else ("Direct connection" if document else None)
            ),
        )
        field(
            group,
            "proxy.httpProxy",
            "HTTP proxy",
            "From Secret (value hidden)"
            if secret
            else public_url(proxy.get("httpProxy"), origin_only=True),
        )
        field(
            group,
            "proxy.httpsProxy",
            "HTTPS proxy",
            "From Secret (value hidden)"
            if secret
            else public_url(proxy.get("httpsProxy"), origin_only=True),
        )
        field(group, "proxy.noProxy", "NO_PROXY bypass list", proxy.get("noProxy"))
        field(group, "proxy.existingSecret", "Proxy Secret reference", secret)

        group = section(
            "authentication",
            "Authentication",
            "Passwords, session keys, client secrets and role mappings are not displayed.",
        )
        for key, label, value in (
            (
                "localAdmin.enabled",
                "Local administrator login",
                settings.local_admin_enabled,
            ),
            (
                "localAdmin.username",
                "Local bootstrap username",
                settings.local_admin_username if settings.local_admin_enabled else None,
            ),
            (
                "localAdmin.allowInsecureBootstrapPassword",
                "Allow short test bootstrap password",
                settings.local_admin_allow_insecure_bootstrap_password
                if settings.local_admin_enabled
                else None,
            ),
            (
                "trustedProxyCIDRs",
                "Trusted ingress proxies",
                settings.trusted_proxy_cidrs,
            ),
            ("oidc.enabled", "OIDC login", settings.oidc_enabled),
            (
                "oidc.issuer",
                "OIDC issuer",
                public_url(settings.oidc_issuer) if settings.oidc_enabled else None,
            ),
            (
                "oidc.clientID",
                "OIDC client ID",
                settings.oidc_client_id if settings.oidc_enabled else None,
            ),
            (
                "oidc.audience",
                "API token audience",
                settings.oidc_audience if settings.oidc_enabled else None,
            ),
            ("session.seconds", "Session lifetime (seconds)", settings.session_seconds),
            (
                "authSecret",
                "Session/bootstrap Secret reference",
                management.get("authSecret"),
            ),
        ):
            field(group, key, label, value)

        group = section("operations", "Measurements and retention")
        for namespace, labels in (
            (
                "storage",
                [
                    ("enabled", "Storage measurements"),
                    ("capacitySeconds", "Capacity interval (seconds)"),
                    ("usageSeconds", "Repository scan interval (seconds)"),
                ],
            ),
            ("validation", [("enabled", "Read-only repository validation")]),
            (
                "logSpool",
                [
                    ("enabled", "Persistent log spool"),
                    ("maxBytes", "Maximum spool bytes per repository"),
                ],
            ),
            (
                "notifications",
                [
                    ("enabled", "Notifications configured"),
                    ("stalledMinutes", "Stalled activity threshold (minutes)"),
                    ("lowSpacePercent", "Low-space threshold (%)"),
                ],
            ),
        ):
            values = management.get(namespace, {})
            for key, label in labels:
                field(group, namespace + "." + key, label, values.get(key))
        for key, label, value in (
            ("logDays", "Log retention (days)", settings.log_days),
            ("historyDays", "Run retention (days)", settings.history_days),
            ("auditDays", "Audit retention (days)", settings.audit_days),
        ):
            field(group, "retention." + key, label, value)
        group = section(
            "resources",
            "Management resources",
            "Resource requests and limits configured for API and controller containers.",
        )
        resources(group, "resources", management.get("resources", {}))

        with sessions() as db:
            for repo in db.scalars(
                select(Repository)
                .where(Repository.archived.is_(False))
                .order_by(Repository.name)
            ):
                if not identity.allows(repo.key):
                    continue
                config = repo.config
                group = section(
                    "repository:" + repo.id,
                    repo.name,
                    "Repository settings observed by the controller from the Helm catalog.",
                    repo.id,
                )
                for key, label, value in (
                    ("id", "Stable repository key", repo.key),
                    ("type", "Repository format", repo.kind),
                    (
                        "category",
                        "Repository category",
                        config.get("category", "") or "Uncategorized",
                    ),
                    ("mode", "Content mode", config.get("mode", "mirror")),
                    ("url", "Package URL", public_url(config.get("url"))),
                    ("schedule", "Sync schedule", config.get("schedule")),
                    (
                        "timeZone",
                        "Schedule timezone",
                        config.get("timeZone") if config.get("schedule") else "",
                    ),
                    (
                        "suspend",
                        "Scheduled sync suspended",
                        config.get("suspend", False),
                    ),
                    (
                        "trigger.enabled",
                        "Manual sync enabled",
                        config.get("manualTriggerEnabled", False),
                    ),
                    (
                        "access.enabled",
                        "Download credentials required",
                        config.get("access", {}).get("enabled", False),
                    ),
                    (
                        "access.mode",
                        "Download authentication mode",
                        config.get("access", {}).get("mode", "basic")
                        if config.get("access", {}).get("enabled")
                        else "Public",
                    ),
                    (
                        "publishing.enabled",
                        "Hosted publishing",
                        config.get("publishing", {}).get("enabled", False),
                    ),
                    (
                        "retention.enabled",
                        "Package grace period enabled",
                        config.get("retention", {}).get("enabled", False),
                    ),
                    (
                        "retention.days",
                        "Package grace period (days)",
                        config.get("retention", {}).get("days"),
                    ),
                    (
                        "observedAt",
                        "Configuration observed at",
                        repo.observed_at.isoformat(),
                    ),
                ):
                    field(group, key, label, value)
                field(
                    group,
                    "bootstrap.enabled",
                    "Credentials managed by Helm",
                    config.get("bootstrap", {}).get("enabled", False),
                )
                field(
                    group,
                    "bootstrap.revision",
                    "Credential bootstrap revision",
                    config.get("bootstrap", {}).get("revision"),
                )
                storage = config.get("storage", {})
                for key, label, value in (
                    ("type", "Storage type", storage.get("type")),
                    ("subPath", "Repository subdirectory", storage.get("subPath")),
                    ("nfs.server", "NFS server", storage.get("nfs", {}).get("server")),
                    ("nfs.path", "NFS export", storage.get("nfs", {}).get("path")),
                    ("claim", "PVC claim", storage.get("claim")),
                    (
                        "capacityGroup",
                        "Shared capacity group",
                        storage.get("capacityGroup"),
                    ),
                ):
                    field(group, "storage." + key, label, value)
                if config.get("apt"):
                    apt = config["apt"]
                    for key, label in (
                        ("host", "Upstream host"),
                        ("root", "Upstream root"),
                        ("suites", "APT suites"),
                        ("components", "APT components"),
                        ("architectures", "APT architectures"),
                        ("source", "Source packages"),
                        ("includePackages", "Mirrored packages only"),
                        ("excludePackages", "Excluded packages"),
                    ):
                        field(group, "apt." + key, label, apt.get(key))
                for kind in ("apt", "rpm", "apk", "pacman"):
                    if config.get(kind) and config.get("mode", "mirror") == "mirror":
                        field(
                            group,
                            kind + ".method",
                            "Upstream method",
                            config[kind].get("method", "https"),
                        )
                if config.get("pacman"):
                    for key, label in (
                        ("baseurl", "Upstream URL"),
                        ("repositories", "Pacman repositories"),
                        ("architectures", "Pacman architectures"),
                        ("includeFiles", "File database"),
                        ("requireDatabaseSignature", "Require database signatures"),
                    ):
                        value = config["pacman"].get(key)
                        field(
                            group,
                            "pacman." + key,
                            label,
                            public_url(value) if key == "baseurl" else value,
                        )
                if config.get("apk"):
                    for key, label in (
                        ("baseurl", "Upstream URL"),
                        ("branches", "Alpine branches"),
                        ("repositories", "Alpine repositories"),
                        ("architectures", "Alpine architectures"),
                        ("indexFormat", "APK index format"),
                    ):
                        value = config["apk"].get(key)
                        field(
                            group,
                            "apk." + key,
                            label,
                            public_url(value) if key == "baseurl" else value,
                        )
                if config.get("rpm"):
                    field(
                        group,
                        "rpm.releasever",
                        "RPM release version",
                        config["rpm"].get("releasever"),
                    )
                ingress(group, config.get("ingress", {}))
                for key, title in (("syncResources", "Sync"), ("webResources", "Web")):
                    values = config.get(key, {})
                    for category in ("requests", "limits"):
                        for resource in ("cpu", "memory"):
                            field(
                                group,
                                key + "." + category + "." + resource,
                                title + " " + category + " " + resource,
                                values.get(category, {}).get(resource),
                            )
        return {"deployment_metadata_available": bool(document), "sections": sections}
