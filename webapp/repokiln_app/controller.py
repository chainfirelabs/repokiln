import hashlib
import json
import logging
import posixpath
import re
import time
import zlib
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import delete, select, text, update

from .db import (
    ACTIVE,
    Artifact,
    Attempt,
    Audit,
    BrowserSession,
    Checkpoint,
    ControllerState,
    Event,
    LogChunk,
    Repository,
    Run,
    Snapshot,
    StorageSample,
    StorageTarget,
    database,
    now,
)
from .redaction import redact
from .settings import Settings

LOG = logging.getLogger(__name__)


def date(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def log_timestamp(value):
    # CRI timestamps can omit trailing fractional zeros. Normalize before lexical
    # ordering so .1Z sorts before .12Z, with full nanosecond precision retained.
    match = re.fullmatch(
        r"(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d{1,9}))?(Z|[+-]\d{2}:\d{2})",
        value,
    )
    if not match:
        raise ValueError("Invalid Kubernetes log timestamp")
    base = datetime.fromisoformat(
        match[1] + match[3].replace("Z", "+00:00")
    ).astimezone(timezone.utc)
    return (
        base.strftime("%Y-%m-%dT%H:%M:%S") + "." + (match[2] or "").ljust(9, "0") + "Z"
    )


def job_state(job):
    status = job.get("status", {})
    conditions = {
        item["type"]: item
        for item in status.get("conditions", [])
        if item.get("status") == "True"
    }
    if "Complete" in conditions:
        return "succeeded", None
    if "Failed" in conditions:
        return "failed", redact(conditions["Failed"].get("reason", "Job failed"))
    return ("running" if status.get("active") else "pending"), None


def transition(db, run, state, reason=None):
    if run.state != state or run.reason != reason:
        run.state, run.reason = state, reason
        db.add(Event(run_id=run.id, state=state, detail=reason))
    if state not in ACTIVE and run.finished_at is None:
        run.finished_at = now()


def publication_promoted(db, run, timestamp):
    if run.operation != "publish":
        return
    run.payload = {**run.payload, "publicationPromoted": True}
    for identifier in run.payload.get("artifact_ids", []):
        artifact = db.get(Artifact, identifier)
        if artifact and artifact.repository_id == run.repository_id:
            artifact.state = "published"
            artifact.published_at = timestamp
    for identifier in run.payload.get("retire_ids", []):
        artifact = db.get(Artifact, identifier)
        if artifact and artifact.repository_id == run.repository_id:
            artifact.state = "retired"
            artifact.retired_at = timestamp


def storage_root(repo):
    storage = repo.config["storage"]
    if storage["type"] == "nfs":
        return (
            "nfs",
            storage["nfs"]["server"].lower(),
            storage["nfs"]["path"].rstrip("/") + "/" + storage.get("subPath", ""),
        )
    return ("pvc", storage.get("claim", ""), storage.get("subPath", ""))


def roots_conflict(left, right):
    a, b = storage_root(left), storage_root(right)
    if a[:2] != b[:2]:
        return False
    # Only repository content roots conflict. Legacy /export/repository and
    # /export/docker/repository are independent despite sharing the export.
    x, y = a[2].rstrip("/") + "/repository", b[2].rstrip("/") + "/repository"
    return x == y or x.startswith(y + "/") or y.startswith(x + "/")


def conflicting_roots(repositories):
    groups = {}
    for repo in repositories:
        if repo.archived:
            continue
        root = storage_root(repo)
        groups.setdefault(root[:2], []).append(
            (posixpath.normpath(root[2].rstrip("/") + "/repository"), repo.id)
        )
    conflicts = set()
    for roots in groups.values():
        stack = []
        for path, identifier in sorted(
            roots, key=lambda item: tuple(item[0].split("/"))
        ):
            while stack and not (
                path == stack[-1][0] or path.startswith(stack[-1][0] + "/")
            ):
                stack.pop()
            if stack:
                conflicts.update((identifier, stack[-1][1]))
            stack.append((path, identifier))
    return conflicts


class Controller:
    def __init__(self, settings, sessions, kube):
        self.settings, self.sessions, self.kube = settings, sessions, kube

    def catalog(self):
        items = []
        for config in self.kube.catalogs(self.settings.release):
            catalog = json.loads(config["data"]["repositories.json"])
            if catalog.get("version") != 1:
                raise ValueError("Unsupported catalog version")
            items.extend(catalog["repositories"])
        keys = [item["id"] for item in items]
        if len(keys) != len(set(keys)):
            raise ValueError("Duplicate catalog identity")
        return items

    def reconcile(self):
        catalog = self.catalog()
        jobs = self.kube.jobs(self.settings.release)
        timestamp = now()
        with self.sessions.begin() as db:
            seen = set()
            for item in catalog:
                from .identifiers import repository_id

                identifier = repository_id(self.settings, item["id"])
                seen.add(identifier)
                repo = db.get(Repository, identifier)
                if repo is None:
                    repo = Repository(
                        id=identifier,
                        key=item["id"],
                        name=item["name"],
                        kind=item["type"],
                        config=item,
                        config_hash=item["configHash"],
                    )
                    db.add(repo)
                repo.name, repo.kind = item["name"], item["type"]
                if repo.config != item:
                    repo.config = item
                repo.config_hash = item["configHash"]
                repo.observed_at, repo.archived, repo.live_busy = (
                    timestamp,
                    False,
                    False,
                )
            db.flush()
            repositories = db.scalars(select(Repository)).all()
            for repo in repositories:
                if repo.id in seen and not db.scalar(
                    select(Snapshot.id).where(
                        Snapshot.repository_id == repo.id,
                        Snapshot.config_hash == repo.config_hash,
                    )
                ):
                    db.add(
                        Snapshot(
                            repository_id=repo.id,
                            config_hash=repo.config_hash,
                            config=repo.config,
                        )
                    )
            by_key = {repo.key: repo for repo in repositories if repo.id in seen}
            by_name = {repo.name: repo for repo in repositories if repo.id in seen}
            for repo in repositories:
                repo.archived = repo.id not in seen
            conflicts = conflicting_roots(repositories)
            for repo in repositories:
                repo.conflict = (
                    "Repository content directories overlap on shared storage"
                    if repo.id in conflicts
                    else None
                )
            job_uids = set()
            for job in jobs:
                labels = job["metadata"].get("labels", {})
                repo = by_key.get(labels.get("repokiln-repository-id")) or by_name.get(
                    labels.get("repokiln-repository")
                )
                if repo is None:
                    previous = db.scalar(
                        select(Run).where(Run.job_uid == job["metadata"]["uid"])
                    )
                    repo = (
                        db.get(Repository, previous.repository_id) if previous else None
                    )
                if repo is None:
                    continue
                if labels.get("repokiln-kind") in ("measurement", "maintenance"):
                    continue
                # Recognize only jobs associated with this CronJob or carrying
                # the exact instance/repository labels in the approved namespace.
                if labels.get("app.kubernetes.io/instance") != self.settings.release:
                    continue
                uid = job["metadata"]["uid"]
                job_uids.add(uid)
                run = db.scalar(select(Run).where(Run.job_uid == uid))
                requested = labels.get("repokiln-run-id")
                if run is None and requested:
                    candidate = db.get(Run, requested)
                    if (
                        candidate
                        and candidate.repository_id == repo.id
                        and job["metadata"]["name"] == "repokiln-" + candidate.id
                    ):
                        run = candidate
                if run is None:
                    owner = job["metadata"].get("ownerReferences", [])
                    origin = (
                        "scheduled"
                        if any(
                            ref.get("kind") == "CronJob"
                            and ref.get("name") == repo.config["cronJob"]
                            for ref in owner
                        )
                        else "external"
                    )
                    run = Run(
                        repository_id=repo.id,
                        job_uid=uid,
                        origin=origin,
                        state="pending",
                        operation={
                            "publish": "publish",
                            "validation": "validate",
                            "snapshot": "snapshot",
                            "replicate": "replicate",
                        }.get(labels.get("repokiln-kind"), "sync"),
                        snapshot=repo.config,
                        config_hash=job["metadata"]
                        .get("annotations", {})
                        .get("repokiln-config-hash", repo.config_hash),
                        requested_at=date(job["metadata"].get("creationTimestamp"))
                        or timestamp,
                    )
                    db.add(run)
                    db.flush()
                run.job_uid, run.job_name = uid, job["metadata"]["name"]
                state, reason = job_state(job)
                if run.state == "cancelled":
                    # A cancelled Job stays listed until its pods terminate
                    # (foreground deletion): keep the repository busy so no
                    # new sync overlaps it, but never revive the run.
                    repo.live_busy = repo.live_busy or state in ACTIVE
                    continue
                previous_state = run.state
                transition(db, run, state, reason)
                if state == "succeeded" and previous_state != "succeeded":
                    publication_promoted(db, run, timestamp)
                run.started_at = (
                    date(job.get("status", {}).get("startTime")) or run.started_at
                )
                run.finished_at = (
                    date(job.get("status", {}).get("completionTime")) or run.finished_at
                )
                if state == "succeeded" and run.operation in (
                    "sync",
                    "publish",
                    "replicate",
                ):
                    repo.last_success = max(
                        filter(None, [repo.last_success, run.finished_at or timestamp])
                    )
                repo.live_busy = repo.live_busy or state in ACTIVE
            for run in db.scalars(
                select(Run).where(Run.state.in_(("pending", "running")))
            ).all():
                if run.job_uid and run.job_uid not in job_uids:
                    transition(
                        db,
                        run,
                        "unknown",
                        "Job disappeared before a final result was observed",
                    )
            health = db.get(ControllerState, "observer")
            if health:
                health.observed_at = timestamp
            else:
                db.add(
                    ControllerState(
                        id="observer", observed_at=timestamp, coverage_start=timestamp
                    )
                )
        return jobs

    def dispatch(self):
        self.dispatch_jobs = None
        with self.sessions() as db:
            identifiers = list(
                db.scalars(
                    select(Run.id)
                    .where(Run.state.in_(("requested", "dispatching")))
                    .order_by(Run.requested_at)
                    .limit(20)
                )
            )
        for identifier in identifiers:
            with self.sessions.begin() as db:
                run = db.get(Run, identifier, with_for_update=True)
                if run.state not in ("requested", "dispatching"):
                    continue
                if run.cancel_requested_at and not run.job_uid:
                    # Leave it for cancel(): it also removes a Job whose create
                    # response was lost, which only the deterministic name finds.
                    continue
                repo = db.get(Repository, run.repository_id)
                snapshot = dict(repo.config)
                run_id, repo_id, name = run.id, repo.id, repo.name
                operation, payload = run.operation, dict(run.payload)
                transition(db, run, "dispatching")
            job_name = "repokiln-" + run_id
            existing = self.kube.job(job_name)
            if existing:
                labels = existing["metadata"].get("labels", {})
                if labels.get("repokiln-run-id") != run_id:
                    self.reject(
                        identifier, "Deterministic Job name belongs to another request"
                    )
                    continue
                self.attach(identifier, existing)
                continue
            with self.sessions() as db:
                expired = now() - db.get(Run, identifier).requested_at > timedelta(
                    minutes=5
                )
            if expired:
                self.reject(
                    identifier, "Dispatch deadline exceeded; request was not queued"
                )
                continue
            if operation in ("snapshot", "replicate") and not snapshot.get(
                "replication", {}
            ).get("cronJob"):
                self.reject(identifier, "Replication policy removed before dispatch")
                continue
            cron_name = (
                snapshot["replication"]["cronJob"]
                if operation in ("snapshot", "replicate")
                else (
                    snapshot["validation"]["cronJob"]
                    if operation == "validate"
                    else snapshot["cronJob"]
                )
            )
            cron = self.kube.cron(cron_name)
            jobs = getattr(self, "dispatch_jobs", None)
            if jobs is None:
                jobs = self.kube.jobs(self.settings.release)
                self.dispatch_jobs = jobs
            conflict = next(
                (
                    job
                    for job in jobs
                    if job["metadata"].get("labels", {}).get("repokiln-repository")
                    == name
                    and job["metadata"].get("labels", {}).get("repokiln-kind")
                    not in ("measurement", "maintenance")
                    and job_state(job)[0] in ACTIVE
                ),
                None,
            )
            with self.sessions() as db:
                repo = db.get(Repository, repo_id)
                allowed = (
                    operation in ("snapshot", "replicate")
                    and bool(repo.config.get("replication", {}).get("cronJob"))
                    or (
                        not repo.archived
                        and not repo.conflict
                        and (
                            repo.config.get("publishing", {}).get("enabled")
                            if operation == "publish"
                            else (
                                repo.config.get("validation", {}).get("enabled")
                                if operation == "validate"
                                else repo.config["manualTriggerEnabled"]
                            )
                        )
                    )
                )
                allowed = allowed and not repo.archived and not repo.conflict
                same_config = repo.config_hash == snapshot["configHash"]
            if conflict or not allowed or not same_config:
                self.reject(
                    identifier,
                    "Overlapping sync; request was not queued"
                    if conflict
                    else "Repository policy/configuration changed",
                )
                continue
            # A chart change after the last catalog observation must fail closed.
            cron_hash = (
                cron["metadata"].get("annotations", {}).get("repokiln-config-hash")
            )
            if cron_hash != snapshot["configHash"]:
                self.reject(identifier, "CronJob configuration changed before dispatch")
                continue
            spec = deepcopy(cron["spec"]["jobTemplate"]["spec"])
            spec.setdefault("ttlSecondsAfterFinished", 3600)
            spec["podFailurePolicy"] = {
                "rules": [
                    {
                        "action": "FailJob",
                        "onExitCodes": {
                            "containerName": "sync",
                            "operator": "In",
                            "values": [75],
                        },
                    }
                ]
            }
            labels = deepcopy(cron["spec"]["jobTemplate"]["metadata"]["labels"])
            labels.update(
                {
                    "repokiln-run-id": run_id,
                    "repokiln-kind": {
                        "publish": "publish",
                        "validate": "validation",
                        "snapshot": "snapshot",
                        "replicate": "replicate",
                    }.get(operation, "sync"),
                }
            )
            if operation in ("snapshot", "replicate"):
                container = next(
                    c
                    for c in spec["template"]["spec"]["containers"]
                    if c["name"] == "sync"
                )
                container["args"] += [
                    "--generation",
                    run_id if operation == "snapshot" else payload["generation"],
                ]
                if operation == "replicate":
                    container["args"] += ["--repository", payload["repository"]]
            if operation == "publish":
                manifest_name = job_name + "-manifest"
                self.kube.ensure_manifest(
                    manifest_name,
                    {
                        key: payload[key]
                        for key in (
                            "generation",
                            "artifacts",
                            "known",
                            "restore_generation",
                        )
                        if key in payload
                    },
                    labels,
                )
                pod = spec["template"]["spec"]
                pod.setdefault("volumes", []).append(
                    {"name": "publication", "configMap": {"name": manifest_name}}
                )
                container = next(
                    item for item in pod["containers"] if item["name"] == "sync"
                )
                container.setdefault("volumeMounts", []).append(
                    {
                        "name": "publication",
                        "mountPath": "/publication",
                        "readOnly": True,
                    }
                )
            job = self.kube.create_job(
                {
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "metadata": {"name": job_name, "labels": labels},
                    "spec": spec,
                }
            )
            self.attach(identifier, job)
            if self.dispatch_jobs is not None:
                self.dispatch_jobs.append(job)

    def cancel(self):
        """Carry out operator cancellation requests recorded by the API."""
        with self.sessions() as db:
            identifiers = list(
                db.scalars(
                    select(Run.id)
                    .where(
                        Run.state.in_(ACTIVE),
                        Run.cancel_requested_at.is_not(None),
                    )
                    .order_by(Run.cancel_requested_at)
                    .limit(20)
                )
            )
        for identifier in identifiers:
            with self.sessions() as db:
                run = db.get(Run, identifier)
                job_uid, actor = run.job_uid, run.cancel_requested_by
                job_name = run.job_name or "repokiln-" + run.id
            job = self.kube.job(job_name)
            if job and job_uid and job["metadata"]["uid"] != job_uid:
                job = None
            if job and not job_uid and (
                job["metadata"].get("labels", {}).get("repokiln-run-id") != identifier
            ):
                job = None
            if job and job_state(job)[0] not in ACTIVE:
                # Finished before we got here: reconcile records the real outcome.
                continue
            if job and not self.kube.delete_job(job_name, job["metadata"]["uid"]):
                # Replaced or already gone between read and delete; retry next pass.
                continue
            with self.sessions.begin() as db:
                run = db.get(Run, identifier, with_for_update=True)
                if run.state not in ACTIVE:
                    continue
                if job:
                    run.job_uid, run.job_name = job["metadata"]["uid"], job_name
                transition(
                    db,
                    run,
                    "cancelled",
                    "Cancelled by operator request"
                    + ("; the Job and its pods were deleted" if job else ""),
                )
                db.add(
                    Audit(
                        actor=actor or "controller",
                        action="cancel",
                        repository_id=run.repository_id,
                        result="cancelled",
                    )
                )

    def attach(self, identifier, job):
        with self.sessions.begin() as db:
            run = db.get(Run, identifier, with_for_update=True)
            run.job_uid, run.job_name = job["metadata"]["uid"], job["metadata"]["name"]
            if run.state == "cancelled":
                return
            state, reason = job_state(job)
            transition(db, run, state, reason)

    def reject(self, identifier, reason):
        with self.sessions.begin() as db:
            run = db.get(Run, identifier)
            transition(db, run, "rejected", reason)
            db.add(
                Audit(
                    actor=run.actor or "controller",
                    action="dispatch",
                    repository_id=run.repository_id,
                    result="rejected",
                )
            )

    def collect(self, jobs):
        self.completed_jobs = getattr(self, "completed_jobs", set()) & {
            j["metadata"]["uid"] for j in jobs
        }
        ordered = sorted(
            (j for j in jobs if j["metadata"]["uid"] not in self.completed_jobs),
            key=lambda job: job_state(job)[0] not in ACTIVE,
        )
        if not ordered:
            return
        start = getattr(self, "collection_cursor", 0) % len(ordered)
        deadline = time.monotonic() + 20
        for offset in range(len(ordered)):
            index = (start + offset) % len(ordered)
            try:
                self.collect_job(ordered[index])
            except Exception:
                LOG.warning(
                    "Job log/measurement collection unavailable; continuing other Jobs"
                )
            self.collection_cursor = index + 1
            if time.monotonic() > deadline:
                break

    def collect_job(self, job):
        labels = job["metadata"].get("labels", {})
        if labels.get("repokiln-kind") == "maintenance":
            return
        if labels.get("repokiln-kind") == "measurement":
            self.measurement(job)
            return
        with self.sessions() as db:
            run = db.scalar(select(Run).where(Run.job_uid == job["metadata"]["uid"]))
            run_id = run.id if run else None
        if not run_id:
            return
        for pod in self.kube.pods(job["metadata"]["name"]):
            owners = pod["metadata"].get("ownerReferences", [])
            if not any(owner.get("uid") == job["metadata"]["uid"] for owner in owners):
                continue
            self.attempt(run_id, pod)
        if job_state(job)[0] not in ACTIVE:
            with self.sessions() as db:
                attempts = db.scalars(
                    select(Attempt).where(Attempt.run_id == run_id)
                ).all()
                if attempts and all(
                    a.log_status in ("complete", "expired") for a in attempts
                ):
                    self.completed_jobs = getattr(self, "completed_jobs", set())
                    self.completed_jobs.add(job["metadata"]["uid"])

    def attempt(self, run_id, pod):
        status = pod.get("status", {})
        container = next(
            (
                value
                for value in status.get("containerStatuses", [])
                if value["name"] == "sync"
            ),
            {},
        )
        terminal = container.get("state", {}).get("terminated", {})
        waiting = container.get("state", {}).get("waiting", {})
        with self.sessions.begin() as db:
            attempt = db.scalar(
                select(Attempt).where(Attempt.pod_uid == pod["metadata"]["uid"])
            )
            if not attempt:
                attempt = Attempt(
                    run_id=run_id,
                    pod_uid=pod["metadata"]["uid"],
                    pod_name=pod["metadata"]["name"],
                    state="Pending",
                )
                db.add(attempt)
                db.flush()
            attempt.state = status.get("phase", "Unknown")
            attempt.exit_code = terminal.get("exitCode")
            attempt.image = container.get("imageID", container.get("image"))
            reason = (
                terminal.get("reason") or waiting.get("reason") or status.get("reason")
            )
            attempt.reason = (
                "lock_contention" if attempt.exit_code == 75 else redact(reason or "")
            )
            identifier, cursor, count = (
                attempt.id,
                attempt.log_cursor,
                attempt.cursor_count,
            )
            if "running" not in container.get("state", {}) and not terminal:
                return
            finished_logs = attempt.log_status in ("complete", "expired")
            run = db.get(Run, run_id)
            spool_config = db.get(Repository, run.repository_id).config.get(
                "logSpool", {}
            )
            spool_active = any(
                env.get("name") == "REPOKILN_LOG_SPOOL"
                for item in pod.get("spec", {}).get("containers", [])
                if item["name"] == "sync"
                for env in item.get("env", [])
            )
        if spool_active and spool_config.get("enabled"):
            from .spool import collect

            collect(self, identifier, bool(terminal))
            return
        if finished_logs:
            return
        since = (
            max(1, int((now() - date(cursor)).total_seconds()) + 2) if cursor else None
        )
        try:
            content = self.kube.logs(pod["metadata"]["name"], since_seconds=since)
        except Exception:
            with self.sessions.begin() as db:
                db.get(Attempt, identifier).log_status = "unavailable"
            return
        with self.sessions.begin() as db:
            attempt = db.get(Attempt, identifier)
            lines, latest, latest_count, skipped = [], cursor, count, 0
            for line in content.splitlines(keepends=True):
                timestamp, sep, message = line.partition(" ")
                if not sep:
                    continue
                timestamp = log_timestamp(timestamp)
                if cursor and timestamp < cursor:
                    continue
                if timestamp == cursor:
                    skipped += 1
                    if skipped <= count:
                        continue
                if timestamp != latest:
                    latest, latest_count = timestamp, 0
                latest_count += 1
                clean = redact(message)
                lines.append(timestamp + " " + clean)
                if clean.startswith("REPOKILN_EVENT "):
                    try:
                        progress = json.loads(clean.removeprefix("REPOKILN_EVENT "))
                        if progress.get("version") == 1:
                            db.get(Run, run_id).progress = {
                                key: progress[key]
                                for key in (
                                    "version",
                                    "stage",
                                    "timestamp",
                                    "status",
                                    "bytes",
                                    "packages",
                                    "total",
                                    "packages_processed",
                                    "packages_total",
                                    "bytes_verified",
                                    "files",
                                    "total_files",
                                    "total_bytes",
                                    "retention",
                                    "validation",
                                )
                                if key in progress
                            }
                            if progress.get("stage") == "publication" and progress.get(
                                "status"
                            ) in ("promoted", "succeeded"):
                                publication_promoted(db, db.get(Run, run_id), now())
                            db.add(
                                Event(
                                    run_id=run_id,
                                    state="progress",
                                    detail=json.dumps(db.get(Run, run_id).progress)[
                                        :65536
                                    ],
                                )
                            )
                    except (ValueError, TypeError):
                        pass
            if lines:
                data = "".join(lines).encode()
                db.add(
                    LogChunk(
                        attempt_id=identifier,
                        content="",
                        compressed=zlib.compress(data),
                        checksum=hashlib.sha256(data).hexdigest(),
                    )
                )
            attempt.log_cursor, attempt.cursor_count = latest, latest_count
            truncated = len(content.encode()) >= 250000
            if truncated or attempt.log_status in ("partial", "unavailable"):
                attempt.log_status = "partial"
            else:
                attempt.log_status = "complete" if terminal else "streaming"

    def measurement(self, job):
        outcome = job_state(job)[0]
        if outcome not in ("succeeded", "failed"):
            return
        with self.sessions() as db:
            if db.get(StorageSample, job["metadata"]["uid"]):
                return
            name = job["metadata"]["labels"].get("repokiln-repository")
            repo = db.scalar(
                select(Repository).where(
                    Repository.name == name, Repository.archived.is_(False)
                )
            )
            repo_id = repo.id if repo else None
        if repo_id is None:
            return
        if outcome == "failed":
            with self.sessions.begin() as db:
                mode = job["metadata"]["labels"].get(
                    "repokiln-measurement-mode", "usage"
                )
                db.add(
                    StorageSample(
                        id=job["metadata"]["uid"],
                        repository_id=repo_id,
                        mode=mode,
                        measured_at=now(),
                        data={
                            "mode": mode,
                            "status": "unavailable",
                            "error": "Measurement Job failed",
                            "timestamp": now().isoformat(),
                        },
                    )
                )
            return
        for pod in self.kube.pods(job["metadata"]["name"]):
            if not any(
                ref.get("uid") == job["metadata"]["uid"]
                for ref in pod["metadata"].get("ownerReferences", [])
            ):
                continue
            content = self.kube.measurement_logs(pod["metadata"]["name"])
            for line in content.splitlines():
                if line.startswith("REPOKILN_STORAGE "):
                    sample = json.loads(line.removeprefix("REPOKILN_STORAGE "))
                    with self.sessions.begin() as db:
                        from .storage import target_id

                        repo = db.get(Repository, repo_id)
                        target = target_id(repo, self.settings.namespace)
                        record = db.get(StorageTarget, target)
                        if not record:
                            db.add(
                                StorageTarget(
                                    id=target, identity=repo.config["storage"]
                                )
                            )
                            db.flush()
                        db.add(
                            StorageSample(
                                id=job["metadata"]["uid"],
                                repository_id=repo_id,
                                target_id=target,
                                mode=sample["mode"],
                                data=sample,
                                measured_at=date(sample["timestamp"]),
                            )
                        )
                    return

    def purge(self):
        timestamp = now()
        with self.sessions.begin() as db:
            db.execute(
                delete(BrowserSession).where(BrowserSession.expires_at < timestamp)
            )
            expired_logs = (
                select(LogChunk.id)
                .where(
                    LogChunk.created_at
                    < timestamp - timedelta(days=self.settings.log_days)
                )
                .order_by(LogChunk.id)
                .limit(1000)
            )
            old_logs = select(LogChunk.attempt_id).where(LogChunk.id.in_(expired_logs))
            db.execute(
                update(Attempt)
                .where(Attempt.id.in_(old_logs))
                .values(log_status="expired")
            )
            db.execute(delete(LogChunk).where(LogChunk.id.in_(expired_logs)))
            expired = (
                select(Run.id)
                .where(
                    Run.finished_at
                    < timestamp - timedelta(days=self.settings.history_days),
                    ~Run.state.in_(ACTIVE),
                )
                .limit(200)
            )
            db.execute(delete(Run).where(Run.id.in_(expired)))
            db.execute(
                delete(Audit).where(
                    Audit.created_at
                    < timestamp - timedelta(days=self.settings.audit_days)
                )
            )
            db.execute(
                delete(StorageSample).where(
                    StorageSample.measured_at < timestamp - timedelta(days=90)
                )
            )

    def purge_manifests(self):
        # Keep manifests through Job retries and TTL; reclaim only old, unreferenced objects.
        jobs = self.kube.jobs(self.settings.release)
        referenced = {
            volume.get("configMap", {}).get("name")
            for job in jobs
            for volume in job.get("spec", {})
            .get("template", {})
            .get("spec", {})
            .get("volumes", [])
        }
        for manifest in self.kube.manifests(self.settings.release):
            meta = manifest["metadata"]
            created = date(meta.get("creationTimestamp"))
            if (
                not created
                or now() - created < timedelta(days=1)
                or meta["name"] in referenced
            ):
                continue
            with self.sessions() as db:
                run = db.get(Run, meta.get("labels", {}).get("repokiln-run-id", ""))
                if run and run.state in ACTIVE:
                    continue
            self.kube.delete_manifest(meta["name"])

    def tick(self):
        jobs = self.reconcile()
        from .replication_controller import schedule as schedule_replication

        schedule_replication(self)
        self.cancel()
        self.dispatch()
        self.collect(jobs)
        self.purge()


def main():
    from .kube import Kubernetes

    settings = Settings()
    settings.validate()
    logging.basicConfig(level=logging.INFO)
    engine, sessions = database(settings.database_url)
    controller = Controller(settings, sessions, Kubernetes(settings.namespace))
    # Session-scoped PostgreSQL advisory lock prevents duplicate dispatchers.
    with engine.connect() as leadership:
        if not leadership.scalar(text("SELECT pg_try_advisory_lock(782109823)")):
            raise RuntimeError("Another controller owns this database")
        leadership.commit()
        from .watches import WatchFeed

        with sessions() as db:
            saved = {
                row.id: row.resource_version
                for row in db.scalars(select(Checkpoint)).all()
            }
        feed = WatchFeed(controller.kube, settings.release, saved)
        last_version = -1
        last_full = 0
        last_purge = 0
        jobs = []
        from .replication_controller import start as start_replication

        replication_stop = start_replication(settings, sessions)
        from concurrent.futures import ThreadPoolExecutor

        probe_pool = ThreadPoolExecutor(max_workers=1)
        probe_future, last_probe = None, 0
        try:
            while True:
                # Losing this connection loses leadership: exit, never reconnect
                # silently and race a newly elected dispatcher.
                leadership.execute(text("SELECT 1"))
                leadership.commit()
                counter, versions, healthy = feed.snapshot()
                try:
                    if (
                        counter != last_version
                        or not healthy
                        or time.monotonic() - last_full > 60
                    ):
                        jobs = controller.reconcile()
                        with sessions.begin() as db:
                            for key, value in versions.items():
                                row = db.get(Checkpoint, key)
                                if row:
                                    row.resource_version = value
                                    row.observed_at = now()
                                else:
                                    db.add(
                                        Checkpoint(
                                            id=key,
                                            resource_version=value,
                                            observed_at=now(),
                                        )
                                    )
                        last_version = counter
                        last_full = time.monotonic()
                    else:
                        # Healthy watches mean no catalog/job change was missed.
                        with sessions.begin() as db:
                            db.execute(
                                update(Repository)
                                .where(Repository.archived.is_(False))
                                .values(observed_at=now())
                            )
                            db.get(ControllerState, "observer").observed_at = now()
                    from .replication_controller import schedule as schedule_replication

                    schedule_replication(controller)
                    controller.cancel()
                    controller.dispatch()
                    controller.collect(jobs)
                    if (
                        settings.public_health_checks
                        and time.monotonic() - last_probe >= 30
                        and (probe_future is None or probe_future.done())
                    ):
                        from .endpoints import probe

                        probe_future = probe_pool.submit(probe, sessions)
                        last_probe = time.monotonic()
                    from .storage import dispatch as dispatch_measurements

                    dispatch_measurements(controller, jobs)
                    if time.monotonic() - last_purge > 60:
                        controller.purge()
                        controller.purge_manifests()
                        from .spool import recover

                        recover(controller)
                        from .notifications import evaluate

                        evaluate(sessions, settings)
                        last_purge = time.monotonic()
                    with sessions.begin() as db:
                        db.get(ControllerState, "observer").details = {
                            "dispatcher": "ready",
                            "collector": "active",
                            "watch_healthy": healthy,
                        }
                    Path("/tmp/controller-health").write_text(str(time.time()))
                except Exception as error:
                    LOG.error(
                        "Controller reconciliation failed (%s); observations will become stale",
                        type(error).__name__,
                    )
                    try:
                        with sessions.begin() as db:
                            state = db.get(ControllerState, "observer")
                            if state:
                                state.details = {
                                    "dispatcher": "unavailable",
                                    "error_type": type(error).__name__,
                                }
                    except Exception:
                        pass
                feed.changed.wait(settings.poll_seconds)
                feed.changed.clear()
        finally:
            probe_pool.shutdown(wait=False, cancel_futures=True)
            if replication_stop:
                replication_stop.set()
            feed.close()
