import hashlib
import io
import json
from pathlib import Path
import sys
import threading
from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid

from sqlalchemy import select

from repokiln_app.db import Attempt, Audit, Incident, LogChunk, Run
from repokiln_app.notifications import evaluate
from repokiln_app import spool
from test_application import observer

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "worker"))
import log_spool


def test_spool_chunks_redact_validate_and_cleanup_only_acknowledged(tmp_path):
    root = tmp_path / "spool"
    pod = str(uuid.uuid4())
    stream = io.StringIO()
    writer = log_spool.Writer(
        stream,
        root / pod,
        lambda text: text.replace("private-value", "[REDACTED]"),
        1048576,
    )
    writer.write("private-value hello\n")
    writer.close()
    chunk = log_spool.read_chunk(next((root / pod).glob("*.z")))
    assert "private-value" not in chunk["content"] and "[REDACTED]" in chunk["content"]
    assert json.loads((root / pod / "status.json").read_text())["complete"]
    try:
        log_spool.cleanup(root, {"pod_uid": pod, "receipts": {"1": "0" * 64}})
    except ValueError:
        pass
    else:
        raise AssertionError("Incorrect acknowledgement must fail")
    assert next((root / pod).glob("*.z")).exists()
    log_spool.cleanup(root, {"pod_uid": pod, "receipts": {"1": chunk["sha256"]}})
    assert not (root / pod).exists()


def test_spool_archival_commits_before_scoped_cleanup(settings, factory, catalog):
    catalog["logSpool"] = {
        "enabled": True,
        "readerURL": "http://internal",
        "cleanupCron": "cleanup",
    }
    controller, kube, repository_id = observer(settings, factory, catalog)
    pod = str(uuid.uuid4())
    with factory.begin() as db:
        run = Run(
            repository_id=repository_id,
            state="succeeded",
            origin="external",
            config_hash="a" * 64,
        )
        db.add(run)
        db.flush()
        attempt = Attempt(run_id=run.id, pod_uid=pod, pod_name="pod", state="Succeeded")
        db.add(attempt)
        db.flush()
        attempt_id = attempt.id
    content = "2026-12-03T12:00:00+00:00 archived output\n"
    digest = hashlib.sha256(content.encode()).hexdigest()
    body = {
        "status": {"last_sequence": 1, "complete": True},
        "chunks": [{"sequence": 1, "sha256": digest, "content": content}],
    }
    acknowledged = []

    def cleanup(controller, repo, ack):
        with factory() as db:
            assert db.get(Attempt, attempt_id).spool_cursor == 1
            assert db.scalar(select(LogChunk)) is not None
        acknowledged.append(ack)

    with (
        patch.object(spool, "request", return_value=body),
        patch.object(spool, "cleanup", side_effect=cleanup),
    ):
        spool.collect(controller, attempt_id, True)
        spool.collect(controller, attempt_id, True)
    with factory() as db:
        assert len(db.scalars(select(LogChunk)).all()) == 1
        assert db.get(Attempt, attempt_id).log_status == "complete"
    assert acknowledged[0]["receipts"] == {"1": digest}


def test_orphan_spool_recovers_logs_without_inventing_job_success(
    settings, factory, catalog
):
    catalog["logSpool"] = {
        "enabled": True,
        "readerURL": "http://internal",
        "cleanupCron": "cleanup",
    }
    controller, kube, repository_id = observer(settings, factory, catalog)
    pod = str(uuid.uuid4())
    content = "recovered log\n"
    digest = hashlib.sha256(content.encode()).hexdigest()
    status = {
        "complete": True,
        "last_sequence": 1,
        "job_uid": "deleted-job",
        "job_name": "removed",
    }

    def request(controller, repo, path):
        return (
            {"items": [{"pod_uid": pod, "status": status}]}
            if path == "/inventory"
            else {
                "status": status,
                "chunks": [{"sequence": 1, "sha256": digest, "content": content}],
            }
        )

    with (
        patch.object(spool, "request", side_effect=request),
        patch.object(spool, "cleanup"),
    ):
        spool.recover(controller)
        spool.recover(controller)
    with factory() as db:
        assert len(db.scalars(select(Run)).all()) == 1
        assert db.scalar(select(Run)).state == "unknown"
        assert len(db.scalars(select(LogChunk)).all()) == 1


def test_incidents_deduplicate_and_resolve_only_after_success(
    settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    with factory.begin() as db:
        db.add(
            Run(
                repository_id=identifier,
                state="failed",
                origin="external",
                config_hash="a" * 64,
            )
        )
    evaluate(factory, settings)
    evaluate(factory, settings)
    with factory() as db:
        assert len(db.scalars(select(Incident)).all()) == 1
        assert db.scalar(select(Incident)).state == "open"
    with factory.begin() as db:
        db.add(
            Run(
                repository_id=identifier,
                state="running",
                origin="manual",
                config_hash="a" * 64,
            )
        )
    evaluate(factory, settings)
    with factory() as db:
        assert db.scalar(select(Incident)).state == "open"
    with factory.begin() as db:
        db.add(
            Run(
                repository_id=identifier,
                state="succeeded",
                origin="manual",
                config_hash="a" * 64,
            )
        )
    evaluate(factory, settings)
    with factory() as db:
        assert db.scalar(select(Incident)).state == "resolved"


def test_watch_resumes_checkpoint_and_relists_expired_version():
    from repokiln_app.watches import WatchFeed
    from kubernetes.client.exceptions import ApiException

    feed = object.__new__(WatchFeed)
    feed.lock = threading.Lock()
    feed.changed = threading.Event()
    feed.stopped = threading.Event()
    feed.versions = {"jobs": "expired"}
    feed.counter = 0
    feed.healthy = {}
    feed.watchers = []
    method = Mock(
        return_value=SimpleNamespace(metadata=SimpleNamespace(resource_version="5"))
    )
    calls = []

    class Stream:
        def stop(self):
            pass

        def stream(self, method, namespace, **kwargs):
            calls.append(kwargs["resource_version"])
            if len(calls) == 1:
                raise ApiException(status=410)
            yield {
                "type": "ADDED",
                "raw_object": {"metadata": {"resourceVersion": "6"}},
            }
            feed.stopped.set()

    with (
        patch("repokiln_app.watches.watch.Watch", Stream),
        patch.object(feed.stopped, "wait", return_value=False),
    ):
        feed.run("jobs", method, "repokiln", "repokiln")
    assert calls == ["expired", "5"]
    assert feed.versions["jobs"] == "6" and method.call_count == 1


def test_cursor_pagination_is_stable_across_new_runs_and_bound_to_actor(
    client, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    with factory.begin() as db:
        for _ in range(3):
            db.add(
                Run(
                    repository_id=identifier,
                    state="succeeded",
                    origin="external",
                    config_hash="a" * 64,
                )
            )
    first = client.get("/api/v1/runs?limit=2").json()
    assert first["next_cursor"]
    with factory.begin() as db:
        db.add(
            Run(
                repository_id=identifier,
                state="running",
                origin="external",
                config_hash="a" * 64,
            )
        )
    second = client.get(
        "/api/v1/runs", params={"limit": 2, "cursor": first["next_cursor"]}
    ).json()
    assert len(second["items"]) == 1
    assert not {row["id"] for row in first["items"]} & {
        row["id"] for row in second["items"]
    }
    assert (
        client.get(
            "/api/v1/runs", params={"cursor": first["next_cursor"] + "x"}
        ).status_code
        == 422
    )
    assert (
        client.get(
            "/api/v1/runs", params={"cursor": first["next_cursor"], "state": "failed"}
        ).status_code
        == 422
    )


def test_audit_has_request_context_and_trigger_rate_limit(
    client, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    response = client.post(
        "/api/v1/repositories/" + identifier + "/sync",
        headers={"Idempotency-Key": "context"},
    )
    with factory() as db:
        audit = db.scalar(select(Audit))
        assert audit.request_id == response.headers["X-Request-ID"]
    with factory.begin() as db:
        for _ in range(30):
            db.add(
                Audit(
                    actor="https://idp.example.com/|operator",
                    action="trigger",
                    result="test",
                )
            )
    assert (
        client.post(
            "/api/v1/repositories/" + identifier + "/sync",
            headers={"Idempotency-Key": "rate"},
        ).status_code
        == 429
    )


def test_hosted_usage_accounts_hardlinked_generations_without_double_counting(tmp_path):
    from repokiln_app.measure import measure

    generations = tmp_path / ".generations"
    generation = generations / str(uuid.uuid4())
    generation.mkdir(parents=True)
    data = generation / "package"
    data.write_bytes(b"package")
    incoming = tmp_path / ".incoming"
    incoming.mkdir()
    (incoming / "staged").hardlink_to(data)
    (tmp_path / "repository").symlink_to(generation, target_is_directory=True)
    (tmp_path / "unrelated-repository").mkdir()
    (tmp_path / "unrelated-repository/private").write_bytes(b"x" * 10000)
    sample = measure(tmp_path)
    assert sample["status"] == "complete"
    assert sample["published"]["apparent_bytes"] == 7
    assert sample["staging"]["shared_hardlink_bytes"] >= 7
    assert sample["attributable_allocated_bytes"] < 30000
    assert sample["capacity"]["reserved_free"] >= 0


def test_configuration_snapshots_persist_changed_safe_revisions(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    kube.items[0]["configHash"] = "b" * 64
    controller.reconcile()
    result = client.get("/api/v1/repositories/" + identifier + "/revisions").json()
    assert len(result["items"]) == 2
    assert {row["config_hash"] for row in result["items"]} == {"a" * 64, "b" * 64}


def test_retention_measurement_reports_pending_bytes_without_deleting(tmp_path):
    from repokiln_app.measure import measure

    root = tmp_path / "mirror"
    (root / "repository").mkdir(parents=True)
    (root / "repository/old.deb").write_bytes(b"retained")
    (root / ".repo-retention.json").write_text(
        json.dumps(
            {
                "version": 1,
                "kind": "apt",
                "pending": {"old.deb": {"since": 100, "fingerprint": [1, 8, 1]}},
            }
        )
    )
    result = measure(root)
    assert result["retention"]["pending_files"] == 1
    assert result["retention"]["pending_apparent_bytes"] == 8
    assert (root / "repository/old.deb").exists()


def test_kubernetes_node_timezone_offsets_preserve_nanosecond_log_order():
    from repokiln_app.controller import log_timestamp

    assert (
        log_timestamp("2026-12-02T13:36:22.299307854-05:00")
        == "2026-12-02T18:36:22.299307854Z"
    )
    assert (
        log_timestamp("2026-12-03T01:00:00.1+05:30") == "2026-12-02T19:30:00.100000000Z"
    )
    assert log_timestamp("2026-12-02T18:36:22.299307854Z") == log_timestamp(
        "2026-12-02T13:36:22.299307854-05:00"
    )


def test_spool_redacts_across_writes_and_never_leaks_to_stdout(tmp_path):
    stream = io.StringIO()
    writer = log_spool.Writer(
        stream,
        tmp_path / str(uuid.uuid4()),
        lambda value: value.replace("fake-secret", "[REDACTED]"),
        1048576,
    )
    writer.write("fake-")
    writer.flush()
    assert stream.getvalue() == ""
    writer.write("secret\n")
    writer.close()
    assert "fake-secret" not in stream.getvalue()
    chunk = log_spool.read_chunk(next(tmp_path.glob("*/*.z")))
    assert "fake-secret" not in chunk["content"]
    assert "[REDACTED]" in chunk["content"]


def test_spool_quota_is_shared_and_acknowledged_cleanup_releases_it(tmp_path):
    root = tmp_path / "spool"
    first = log_spool.Writer(
        io.StringIO(), root / str(uuid.uuid4()), lambda value: value, 1048576
    )
    first.write("first\n")
    first.close()
    path = next(first.root.glob("*.z"))
    size = path.stat().st_size
    second = log_spool.Writer(
        io.StringIO(), root / str(uuid.uuid4()), lambda value: value, size
    )
    second.write("second\n")
    second.close()
    assert second.error
    assert sum(p.stat().st_size for p in root.glob("*/*.z")) == size
    chunk = log_spool.read_chunk(path)
    log_spool.cleanup(
        root, {"pod_uid": first.root.name, "receipts": {"1": chunk["sha256"]}}
    )
    assert json.loads((root / ".quota.json").read_text())["used"] == 0
    third = log_spool.Writer(
        io.StringIO(), root / str(uuid.uuid4()), lambda value: value, 1048576
    )
    third.write("third\n")
    third.close()
    assert not third.error


def test_spool_marks_dropped_oversized_lines_incomplete(tmp_path):
    writer = log_spool.Writer(
        io.StringIO(), tmp_path / str(uuid.uuid4()), lambda value: value, 1048576
    )
    writer.write("x" * 262145)
    writer.write("untrusted remainder\nnext line\n")
    writer.close()
    status = json.loads((writer.root / "status.json").read_text())
    assert status["error"] and not status["complete"]
    assert "untrusted remainder" not in writer.stream.getvalue()
