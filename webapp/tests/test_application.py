from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import tempfile
from unittest.mock import patch

from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select, text

from repokiln_app.auth import Identity, digest
from repokiln_app.controller import Controller
from repokiln_app.db import (
    Attempt,
    BrowserSession,
    Event,
    LogChunk,
    Repository,
    Run,
    StorageSample,
    now,
)
from repokiln_app.measure import measure
from repokiln_app.redaction import redact


class FakeKube:
    def __init__(self, catalog):
        self.items = [deepcopy(catalog)]
        self.job_items, self.pod_items, self.created = [], [], []
        self.deleted = []
        self.output = ""
        self.measurement = ""
        self.fail_create = False

    def catalogs(self, release):
        return [
            {
                "data": {
                    "repositories.json": json.dumps(
                        {"version": 1, "repositories": self.items}
                    )
                }
            }
        ]

    def jobs(self, release):
        return deepcopy(self.job_items)

    def cron(self, name):
        item = next(item for item in self.items if item["cronJob"] == name)
        return {
            "metadata": {
                "name": name,
                "annotations": {"repokiln-config-hash": item["configHash"]},
            },
            "spec": {
                "jobTemplate": {
                    "metadata": {
                        "labels": {
                            "app.kubernetes.io/instance": "repokiln",
                            "repokiln-repository": item["name"],
                        }
                    },
                    "spec": {
                        "template": {
                            "spec": {
                                "restartPolicy": "Never",
                                "containers": [
                                    {"name": "sync", "image": "worker:0.7.0"}
                                ],
                            }
                        }
                    },
                }
            },
        }

    def job(self, name):
        return next(
            (
                deepcopy(job)
                for job in self.job_items
                if job["metadata"]["name"] == name
            ),
            None,
        )

    def create_job(self, body):
        job = deepcopy(body)
        job["metadata"]["uid"] = "job-" + body["metadata"]["name"]
        self.created.append(job)
        self.job_items.append(job)
        if self.fail_create:
            self.fail_create = False
            raise TimeoutError("Response was lost after successful create")
        return job

    def delete_job(self, name, uid):
        # Foreground deletion: the Job stays listed (terminating) until the
        # test removes it, as Kubernetes keeps it until its pods are gone.
        job = next((j for j in self.job_items if j["metadata"]["name"] == name), None)
        if job is None or job["metadata"]["uid"] != uid:
            return False
        job["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
        self.deleted.append((name, uid))
        return True

    def pods(self, name):
        return [
            deepcopy(pod)
            for pod in self.pod_items
            if pod["metadata"].get("labels", {}).get("job-name") == name
        ]

    def logs(self, *args, **kwargs):
        return self.output

    def measurement_logs(self, pod):
        return self.measurement


def observer(settings, factory, catalog):
    kube = FakeKube(catalog)
    controller = Controller(settings, factory, kube)
    controller.reconcile()
    with factory() as db:
        identifier = db.scalar(select(Repository.id))
    return controller, kube, identifier


def external_job(name="external", state="running", kind="sync"):
    status = (
        {"active": 1}
        if state == "running"
        else (
            {
                "conditions": [
                    {
                        "type": "Complete" if state == "succeeded" else "Failed",
                        "status": "True",
                    }
                ]
            }
            if state != "pending"
            else {}
        )
    )
    return {
        "metadata": {
            "name": name,
            "uid": "uid-" + name,
            "labels": {
                "app.kubernetes.io/instance": "repokiln",
                "repokiln-repository": "debian-13",
                "repokiln-kind": kind,
            },
        },
        "status": status,
    }


def test_migration_schema_and_roundtrip(factory, settings):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.downgrade(config, "base")
    command.upgrade(config, "head")
    with factory() as db:
        assert db.scalar(text("SELECT version_num FROM alembic_version")) == "0008"


def test_discovery_safe_inventory_and_archival(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    result = client.get("/api/v1/repositories").json()["items"][0]
    assert result["id"] == identifier
    assert result["content_status"] == "initial_sync_incomplete"
    assert result["http_health"] == "not_measured"
    assert result["storage"] == {}
    kube.items = []
    controller.reconcile()
    assert client.get("/api/v1/repositories").json()["items"] == []
    assert (
        client.get("/api/v1/repositories?archived=true").json()["items"][0]["id"]
        == identifier
    )
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "archived"},
        ).status_code
        == 403
    )


def test_manual_trigger_rejects_overlap_and_replays_idempotency(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    url = f"/api/v1/repositories/{identifier}/sync"
    first = client.post(url, headers={"Idempotency-Key": "once"})
    assert first.status_code == 202, first.text
    assert (
        client.post(url, headers={"Idempotency-Key": "once"}).json()["id"]
        == first.json()["id"]
    )
    second = client.post(url, headers={"Idempotency-Key": "different"})
    assert second.status_code == 409
    assert "not queued" in second.text
    controller.dispatch()
    assert len(kube.created) == 1
    policy = kube.created[0]["spec"]["podFailurePolicy"]["rules"][0]
    assert policy["action"] == "FailJob" and policy["onExitCodes"]["values"] == [75]
    with factory() as db:
        assert len(db.scalars(select(Run)).all()) == 1


def test_concurrent_submissions_reserve_only_one_run(
    client, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    with ThreadPoolExecutor(max_workers=6) as workers:
        results = list(
            workers.map(
                lambda index: (
                    client.post(
                        f"/api/v1/repositories/{identifier}/sync",
                        headers={"Idempotency-Key": "parallel-" + str(index)},
                    ).status_code
                ),
                range(6),
            )
        )
    assert results.count(202) == 1
    assert results.count(409) == 5


def test_pending_external_job_blocks_but_measurements_do_not(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    kube.job_items = [external_job(state="pending")]
    controller.reconcile()
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "blocked"},
        ).status_code
        == 409
    )
    kube.job_items = [external_job("measure", kind="measurement")]
    controller.reconcile()
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "allowed"},
        ).status_code
        == 202
    )


def test_race_after_acceptance_is_terminal_rejection(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync", headers={"Idempotency-Key": "race"}
    ).json()
    kube.job_items = [external_job()]
    controller.dispatch()
    assert not kube.created
    result = client.get(accepted["statusUrl"]).json()
    assert result["state"] == "rejected"
    kube.job_items = []
    controller.dispatch()
    assert not kube.created


def test_lost_create_response_recovers_same_job(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync", headers={"Idempotency-Key": "lost"}
    ).json()
    kube.fail_create = True
    with pytest.raises(TimeoutError):
        controller.dispatch()
    controller.reconcile()
    controller.dispatch()
    assert len(kube.created) == 1
    assert (
        client.get(accepted["statusUrl"]).json()["job_uid"]
        == kube.created[0]["metadata"]["uid"]
    )


def test_disabled_policy_and_stale_observer_fail_closed(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    with factory.begin() as db:
        db.get(Repository, identifier).observed_at = now() - timedelta(minutes=5)
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "stale"},
        ).status_code
        == 503
    )
    controller.reconcile()
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={"Idempotency-Key": "enabled"},
    ).json()
    kube.items[0]["manualTriggerEnabled"] = False
    controller.reconcile()
    controller.dispatch()
    assert client.get(accepted["statusUrl"]).json()["state"] == "rejected"
    assert not kube.created


def test_scoped_authorization_and_log_history(client, app, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    app.state.authenticate = lambda request: Identity(
        "reader", "Reader", ["readers"], settings.role_bindings
    )
    assert client.get("/api/v1/repositories").json()["items"]
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "reader"},
        ).status_code
        == 403
    )
    assert client.get("/api/v1/audit").status_code == 403
    app.state.authenticate = lambda request: Identity(
        "none", "None", ["unknown"], settings.role_bindings
    )
    assert client.get("/api/v1/repositories").json()["items"] == []
    assert client.get(f"/api/v1/repositories/{identifier}").status_code == 404


def test_cookie_auth_csrf_revocation_and_no_anonymous_mode(
    app, settings, factory, catalog
):
    observer(settings, factory, catalog)
    with TestClient(app, base_url=settings.public_url) as client:
        assert client.get("/api/v1/me").status_code == 401
        with factory.begin() as db:
            db.add(
                BrowserSession(
                    digest=digest("opaque-test-cookie"),
                    subject="user",
                    name="User",
                    groups=["ops"],
                    csrf="csrf-test",
                    expires_at=now() + timedelta(hours=1),
                )
            )
        client.cookies.set("__Host-repokiln", "opaque-test-cookie")
        assert client.get("/api/v1/me").json()["name"] == "User"
        assert client.post("/auth/logout").status_code == 403
        assert (
            client.post(
                "/auth/logout",
                headers={"Origin": settings.public_url, "X-CSRF-Token": "csrf-test"},
            ).status_code
            == 204
        )
        assert client.get("/api/v1/me").status_code == 401


def test_logs_deduplicate_and_survive_pod_deletion(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    kube.job_items = [external_job(state="succeeded")]
    kube.pod_items = [
        {
            "metadata": {
                "name": "sync-pod",
                "uid": "pod-1",
                "labels": {"job-name": "external"},
                "ownerReferences": [{"uid": "uid-external"}],
            },
            "status": {
                "phase": "Succeeded",
                "containerStatuses": [
                    {
                        "name": "sync",
                        "imageID": "worker@sha256:123",
                        "state": {"terminated": {"exitCode": 0, "reason": "Completed"}},
                    }
                ],
            },
        }
    ]
    timestamp = now().isoformat().replace("+00:00", "Z")
    kube.output = timestamp + " download https://user:password@proxy.example.com/file\n"
    controller.reconcile()
    controller.collect(kube.job_items)
    controller.collect(kube.job_items)
    with factory() as db:
        run = db.scalar(select(Run))
        run_id = run.id
        assert db.get(Repository, identifier).last_success is not None
        assert len(db.scalars(select(LogChunk)).all()) == 1
        assert db.scalar(select(Attempt)).log_status == "complete"
    kube.job_items, kube.pod_items = [], []
    controller.reconcile()
    log = client.get(f"/api/v1/runs/{run_id}/logs/download")
    assert "password" not in log.text
    assert "[REDACTED]" in log.text
    assert client.get(f"/api/v1/runs/{run_id}").json()["state"] == "succeeded"


def test_same_timestamp_log_cursor_and_structured_progress(settings, factory, catalog):
    controller, kube, _ = observer(settings, factory, catalog)
    kube.job_items = [external_job()]
    pod = {
        "metadata": {
            "name": "p",
            "uid": "p",
            "labels": {"job-name": "external"},
            "ownerReferences": [{"uid": "uid-external"}],
        },
        "status": {
            "phase": "Running",
            "containerStatuses": [{"name": "sync", "state": {"running": {}}}],
        },
    }
    kube.pod_items = [pod]
    stamp = now().isoformat().replace("+00:00", "Z")
    kube.output = stamp + " first\n" + stamp + " second\n"
    controller.reconcile()
    controller.collect(kube.job_items)
    kube.output += (
        stamp + ' REPOKILN_EVENT {"version":1,"stage":"packages","status":"running"}\n'
    )
    controller.collect(kube.job_items)
    controller.collect(kube.job_items)
    with factory() as db:
        chunks = db.scalars(select(LogChunk).order_by(LogChunk.id)).all()
        assert (
            "".join(
                __import__("zlib").decompress(chunk.compressed).decode()
                if chunk.compressed
                else chunk.content
                for chunk in chunks
            ).count("first")
            == 1
        )
        assert (
            "".join(
                __import__("zlib").decompress(chunk.compressed).decode()
                if chunk.compressed
                else chunk.content
                for chunk in chunks
            ).count("second")
            == 1
        )
        assert db.scalar(select(Run)).progress["stage"] == "packages"


def test_shared_storage_isolation_and_duplicate_conflicts(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    other = deepcopy(catalog)
    other.update(id="docker", name="docker", cronJob="repokiln-docker")
    other["storage"]["subPath"] = "docker"
    kube.items.append(other)
    controller.reconcile()
    with factory() as db:
        repositories = db.scalars(select(Repository)).all()
        assert not any(repo.conflict for repo in repositories)
    kube.items[1]["storage"]["subPath"] = "debian-13"
    controller.reconcile()
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "bad-storage"},
        ).status_code
        == 409
    )


def test_storage_scan_hardlinks_symlinks_and_capacity(settings, factory):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "repository").mkdir()
        package = root / "repository/package"
        package.write_bytes(b"content")
        (root / "repository/hardlink").hardlink_to(package)
        (root / "repository/outside").symlink_to("/etc")
        sample = measure(root)
        assert sample["published"]["apparent_bytes"] == 7
        assert sample["published"]["files"] == 1
        assert sample["capacity"]["total"] > 0
        assert measure(root / "missing")["status"] == "unavailable"


def test_redaction():
    assert "secret" not in redact(
        "https://user:secret@proxy Authorization: Bearer secret"
    )


def test_storage_measurements_excluded_from_sync_history(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    job = external_job("measurement", state="succeeded", kind="measurement")
    kube.job_items = [job]
    kube.pod_items = [
        {
            "metadata": {
                "name": "measure-pod",
                "uid": "measure-pod",
                "labels": {"job-name": "measurement"},
                "ownerReferences": [{"uid": "uid-measurement"}],
            }
        }
    ]
    sample = {
        "version": 1,
        "mode": "capacity",
        "timestamp": now().isoformat(),
        "status": "complete",
        "capacity": {"total": 100, "used": 30, "available": 70},
    }
    kube.measurement = "REPOKILN_STORAGE " + json.dumps(sample)
    controller.reconcile()
    controller.collect(kube.job_items)
    controller.collect(kube.job_items)
    assert client.get("/api/v1/runs").json()["items"] == []
    assert (
        client.get(f"/api/v1/repositories/{identifier}/storage").json()["capacity"][
            "data"
        ]["capacity"]["available"]
        == 70
    )
    with factory() as db:
        assert len(db.scalars(select(StorageSample)).all()) == 1


def test_catalog_rename_preserves_identity_and_history(settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    kube.items[0]["name"] = "new-display-name"
    kube.items[0]["cronJob"] = "repokiln-new-display-name"
    controller.reconcile()
    with factory() as db:
        assert len(db.scalars(select(Repository)).all()) == 1
        assert db.get(Repository, identifier).name == "new-display-name"


def test_cron_revision_change_rejects_dispatch(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync", headers={"Idempotency-Key": "config"}
    ).json()
    kube.items[0]["configHash"] = "b" * 64
    controller.dispatch()
    assert client.get(accepted["statusUrl"]).json()["state"] == "rejected"
    assert not kube.created


def test_retention_purges_expired_logs_and_marks_coverage(
    client, settings, factory, catalog
):
    observer(settings, factory, catalog)
    result = client.get("/api/v1/controller").json()
    assert result["coverage_start"] and not result["stale"]
    with factory.begin() as db:
        repo = db.scalar(select(Repository))
        run = Run(
            repository_id=repo.id,
            origin="external",
            state="failed",
            config_hash=repo.config_hash,
            finished_at=now() - timedelta(days=100),
        )
        db.add(run)
        db.flush()
        db.add(Event(run_id=run.id, state="failed"))
        expired_id = run.id
    Controller(settings, factory, FakeKube(catalog)).purge()
    with factory() as db:
        assert db.get(Run, expired_id) is None
        assert not db.scalars(select(Event)).all()


def test_failed_measurement_preserves_last_good_sample(
    client, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    with factory.begin() as db:
        db.add(
            StorageSample(
                id="good",
                repository_id=identifier,
                mode="capacity",
                measured_at=now() - timedelta(minutes=1),
                data={
                    "status": "complete",
                    "capacity": {"total": 100, "available": 70},
                },
            )
        )
        db.add(
            StorageSample(
                id="failed",
                repository_id=identifier,
                mode="capacity",
                measured_at=now(),
                data={"status": "unavailable"},
            )
        )
    result = client.get(f"/api/v1/repositories/{identifier}/storage").json()["capacity"]
    assert result["id"] == "good"
    assert result["data"]["capacity"]["available"] == 70
    assert result["data"]["last_observation_status"] == "unavailable"


def test_storage_target_groups_shared_export_without_summing(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    other = deepcopy(catalog)
    other.update(id="docker", name="docker", cronJob="repokiln-docker")
    other["storage"]["subPath"] = "docker"
    kube.items.append(other)
    controller.reconcile()
    response = client.get("/api/v1/storage-targets").json()
    assert len(response["items"]) == 1
    assert len(response["items"][0]["repositories"]) == 2
    assert not response["items"][0]["independent_capacity_verified"]


def test_partial_log_collection_is_explicit_and_not_repeated(
    settings, factory, catalog
):
    controller, kube, _ = observer(settings, factory, catalog)
    kube.job_items = [external_job(state="succeeded")]
    kube.pod_items = [
        {
            "metadata": {
                "name": "p",
                "uid": "p",
                "labels": {"job-name": "external"},
                "ownerReferences": [{"uid": "uid-external"}],
            },
            "status": {
                "phase": "Succeeded",
                "containerStatuses": [
                    {"name": "sync", "state": {"terminated": {"exitCode": 0}}}
                ],
            },
        }
    ]
    stamp = now().isoformat().replace("+00:00", "Z")
    kube.output = stamp + " " + "x" * 251000 + "\n"
    controller.reconcile()
    controller.collect(kube.job_items)
    with factory() as db:
        assert db.scalar(select(Attempt)).log_status == "partial"
        assert len(db.scalars(select(LogChunk)).all()) == 1
    controller.collect(kube.job_items)
    with factory() as db:
        assert len(db.scalars(select(LogChunk)).all()) == 1
        assert db.scalar(select(Attempt)).log_status == "partial"


def test_bad_job_collection_does_not_block_other_jobs(settings, factory, catalog):
    controller, kube, _ = observer(settings, factory, catalog)
    collected = []

    def collect(job):
        if job["metadata"]["name"] == "bad":
            raise RuntimeError("Unavailable logs")
        collected.append(job["metadata"]["name"])

    with patch.object(controller, "collect_job", side_effect=collect):
        controller.collect([external_job("bad"), external_job("good")])
    assert collected == ["good"]


def test_log_timestamp_order_preserves_nanoseconds():
    from repokiln_app.controller import log_timestamp

    assert log_timestamp("2026-12-02T18:00:00.1Z") < log_timestamp(
        "2026-12-02T18:00:00.12Z"
    )
    assert log_timestamp("2026-12-02T18:00:00Z") < log_timestamp(
        "2026-12-02T18:00:00.000000001Z"
    )
    assert log_timestamp("2026-12-02T18:00:00.1Z") == log_timestamp(
        "2026-12-02T18:00:00.100000000Z"
    )


def test_storage_targets_include_scoped_per_repository_usage_and_last_good_samples(
    client, app, settings, factory, catalog
):
    from repokiln_app.auth import Identity

    controller, kube, identifier = observer(settings, factory, catalog)
    other = deepcopy(catalog)
    other.update(id="docker", name="docker", cronJob="repokiln-docker")
    other["storage"]["subPath"] = "docker"
    kube.items.append(other)
    controller.reconcile()
    with factory.begin() as db:
        docker = db.scalar(select(Repository).where(Repository.key == "docker"))
        for key, repo_id, used, count in [
            ("debian", identifier, 200, 20),
            ("docker", docker.id, 50, 5),
        ]:
            db.add(
                StorageSample(
                    id=key + "-usage",
                    repository_id=repo_id,
                    mode="usage",
                    measured_at=now() - timedelta(minutes=10),
                    data={
                        "status": "complete",
                        "published": {"allocated_bytes": used, "files": count},
                        "attributable_allocated_bytes": used + 10,
                    },
                )
            )
        db.add(
            StorageSample(
                id="capacity",
                repository_id=identifier,
                mode="capacity",
                measured_at=now(),
                data={
                    "status": "complete",
                    "capacity": {"total": 1000, "used": 400, "available": 600},
                },
            )
        )
        db.add(
            StorageSample(
                id="debian-failed",
                repository_id=identifier,
                mode="usage",
                measured_at=now(),
                data={"status": "unavailable"},
            )
        )
    target = client.get("/api/v1/storage-targets").json()["items"][0]
    assert target["capacity"]["data"]["capacity"]["total"] == 1000
    repositories = {repo["name"]: repo for repo in target["repositories"]}
    assert (
        repositories["debian-13"]["usage"]["data"]["published"]["allocated_bytes"]
        == 200
    )
    assert (
        repositories["debian-13"]["usage"]["data"]["last_observation_status"]
        == "unavailable"
    )
    assert repositories["docker"]["usage"]["data"]["attributable_allocated_bytes"] == 60
    history = client.get(
        f"/api/v1/repositories/{identifier}/storage/history?mode=usage"
    ).json()["items"]
    assert {row["mode"] for row in history} == {"usage"}
    assert len(history) == 2
    app.state.authenticate = lambda request: Identity(
        "reader", "Reader", ["readers"], settings.role_bindings
    )
    target = client.get("/api/v1/storage-targets").json()["items"][0]
    assert [repo["name"] for repo in target["repositories"]] == ["debian-13"]


def test_manual_job_inherits_chart_cleanup_ttl(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    original = kube.cron

    def cron(name):
        value = original(name)
        value["spec"]["jobTemplate"]["spec"]["ttlSecondsAfterFinished"] = 1800
        return value

    kube.cron = cron
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "cleanup"},
        ).status_code
        == 202
    )
    controller.dispatch()
    assert kube.created[0]["spec"]["ttlSecondsAfterFinished"] == 1800


def test_measurement_job_inherits_chart_cleanup_ttl(settings, factory, catalog):
    from repokiln_app.storage import dispatch

    catalog["measurements"] = {
        "enabled": True,
        "capacityCron": catalog["cronJob"],
        "usageCron": catalog["cronJob"],
    }
    controller, kube, _ = observer(settings, factory, catalog)
    original = kube.cron

    def cron(name):
        value = original(name)
        value["spec"]["jobTemplate"]["spec"]["ttlSecondsAfterFinished"] = 1200
        return value

    kube.cron = cron
    dispatch(controller, [])
    assert kube.created
    assert all(job["spec"]["ttlSecondsAfterFinished"] == 1200 for job in kube.created)


def running_manual_sync(client, controller, kube, identifier):
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={"Idempotency-Key": "to-cancel"},
    ).json()
    controller.dispatch()
    kube.job_items[0]["status"] = {"active": 1}
    controller.reconcile()
    return accepted["id"]


def test_cancel_running_sync_deletes_job_and_blocks_overlap_until_gone(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    run_id = running_manual_sync(client, controller, kube, identifier)
    detail = client.get(f"/api/v1/runs/{run_id}").json()
    assert detail["state"] == "running" and detail["can_cancel"]

    response = client.post(f"/api/v1/runs/{run_id}/cancel")
    assert response.status_code == 202, response.text
    detail = client.get(f"/api/v1/runs/{run_id}").json()
    # Recorded only: the API holds no Kubernetes token.
    assert detail["state"] == "running"
    assert detail["cancel_requested_at"] and not detail["can_cancel"]
    assert not kube.deleted
    # Repeat requests are idempotent.
    assert client.post(f"/api/v1/runs/{run_id}/cancel").status_code == 202

    controller.cancel()
    job = kube.created[0]["metadata"]
    assert kube.deleted == [(job["name"], job["uid"])]
    detail = client.get(f"/api/v1/runs/{run_id}").json()
    assert detail["state"] == "cancelled" and detail["finished_at"]
    assert "operator request" in detail["reason"]

    # Pods are still terminating: the run stays cancelled, the repository busy.
    controller.reconcile()
    assert client.get(f"/api/v1/runs/{run_id}").json()["state"] == "cancelled"
    blocked = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={"Idempotency-Key": "too-soon"},
    )
    assert blocked.status_code == 409

    kube.job_items = []
    controller.reconcile()
    assert client.get(f"/api/v1/runs/{run_id}").json()["state"] == "cancelled"
    assert (
        client.post(
            f"/api/v1/repositories/{identifier}/sync",
            headers={"Idempotency-Key": "after"},
        ).status_code
        == 202
    )
    events = client.get(f"/api/v1/runs/{run_id}/events").json()["items"]
    assert [e["state"] for e in events][-2:] == ["cancel_requested", "cancelled"]
    assert client.post(f"/api/v1/runs/{run_id}/cancel").status_code == 202


def test_cancel_before_dispatch_never_creates_a_job(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={"Idempotency-Key": "queued"},
    ).json()
    assert client.post(f"/api/v1/runs/{accepted['id']}/cancel").status_code == 202
    controller.tick()
    assert not kube.created and not kube.deleted
    assert client.get(accepted["statusUrl"]).json()["state"] == "cancelled"


def test_cancel_removes_job_whose_create_response_was_lost(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    accepted = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={"Idempotency-Key": "lost-then-cancel"},
    ).json()
    kube.fail_create = True
    with pytest.raises(TimeoutError):
        controller.dispatch()
    with factory() as db:
        assert db.get(Run, accepted["id"]).job_uid is None
    assert client.post(f"/api/v1/runs/{accepted['id']}/cancel").status_code == 202
    controller.cancel()
    assert kube.deleted == [
        ("repokiln-" + accepted["id"], kube.created[0]["metadata"]["uid"])
    ]
    assert client.get(accepted["statusUrl"]).json()["state"] == "cancelled"


def test_cancel_scheduled_sync(client, settings, factory, catalog):
    controller, kube, identifier = observer(settings, factory, catalog)
    kube.job_items = [external_job("scheduled")]
    controller.reconcile()
    with factory() as db:
        run_id = db.scalar(select(Run.id))
    assert client.post(f"/api/v1/runs/{run_id}/cancel").status_code == 202
    controller.cancel()
    assert kube.deleted == [("scheduled", "uid-scheduled")]
    assert client.get(f"/api/v1/runs/{run_id}").json()["state"] == "cancelled"


def test_job_finishing_before_cancellation_keeps_real_outcome(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    run_id = running_manual_sync(client, controller, kube, identifier)
    assert client.post(f"/api/v1/runs/{run_id}/cancel").status_code == 202
    kube.job_items[0]["status"] = {
        "conditions": [{"type": "Complete", "status": "True"}]
    }
    controller.cancel()
    assert not kube.deleted
    controller.reconcile()
    assert client.get(f"/api/v1/runs/{run_id}").json()["state"] == "succeeded"


def test_cancel_rejects_finished_runs_other_operations_and_viewers(
    client, app, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    kube.job_items = [
        external_job("done", state="succeeded"),
        external_job("check", kind="validation"),
    ]
    controller.reconcile()
    with factory() as db:
        runs = {r.job_name: r.id for r in db.scalars(select(Run))}
    finished = client.post(f"/api/v1/runs/{runs['done']}/cancel")
    assert finished.status_code == 409 and "no longer active" in finished.text
    validation = client.post(f"/api/v1/runs/{runs['check']}/cancel")
    assert validation.status_code == 409 and "Only sync" in validation.text
    assert client.post("/api/v1/runs/missing/cancel").status_code == 404

    kube.job_items = [external_job("live")]
    controller.reconcile()
    with factory() as db:
        live = db.scalar(select(Run.id).where(Run.job_name == "live"))
    app.state.authenticate = lambda request: Identity(
        "reader", "Reader", ["readers"], settings.role_bindings
    )
    assert client.get(f"/api/v1/runs/{live}").json()["can_cancel"] is False
    assert client.post(f"/api/v1/runs/{live}/cancel").status_code == 403
    app.state.authenticate = lambda request: Identity(
        "none", "None", ["unknown"], settings.role_bindings
    )
    assert client.post(f"/api/v1/runs/{live}/cancel").status_code == 404


def stream_ids(client, url, headers=None):
    """Chunk ids sent before the first heartbeat, i.e. before catching up."""
    ids = []
    with client.stream("GET", url, headers=headers or {}) as response:
        assert response.status_code == 200, response.read()
        for line in response.iter_lines():
            if line.startswith("id: "):
                ids.append(int(line[4:]))
            elif line.startswith(": heartbeat"):
                break
    return ids


def test_log_stream_starts_at_tail_and_sends_backlog_without_pausing(
    client, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    with factory.begin() as db:
        run = Run(
            repository_id=identifier,
            origin="manual",
            state="running",
            config_hash="a" * 64,
        )
        db.add(run)
        db.flush()
        attempt = Attempt(
            run_id=run.id, pod_uid="pod-tail", pod_name="sync-tail", state="Running"
        )
        db.add(attempt)
        db.flush()
        db.add_all(
            LogChunk(attempt_id=attempt.id, content=f"[{n:3d}%] line\n")
            for n in range(450)
        )
        db.flush()
        run_id = run.id
        all_ids = list(
            db.scalars(
                select(LogChunk.id)
                .where(LogChunk.attempt_id == attempt.id)
                .order_by(LogChunk.id)
            )
        )
    url = f"/api/v1/runs/{run_id}/logs/stream"
    # Opening a live run jumps to the last chunks instead of replaying history.
    assert stream_ids(client, url + "?tail=300") == all_ids[-300:]
    # Without tail the full backlog (several pages) arrives before any pause.
    assert stream_ids(client, url) == all_ids
    # Reconnects resume from Last-Event-ID; tail never skips missed chunks.
    resumed = stream_ids(
        client, url + "?tail=5", headers={"Last-Event-ID": str(all_ids[99])}
    )
    assert resumed == all_ids[100:]
    # Fewer chunks than the tail: everything is sent.
    assert stream_ids(client, url + "?tail=1000") == all_ids
