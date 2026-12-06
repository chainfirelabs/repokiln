"""Archive immutable worker chunks before dispatching a scoped cleanup Job."""

from copy import deepcopy
import hashlib
import hmac
import json
from pathlib import Path
import uuid
import zlib

import httpx
from sqlalchemy import select
from .db import Attempt, LogChunk, Repository, Run, Event, now


def request(controller, repo, path):
    token = (
        (Path(controller.settings.spool_callers) / repo.key / "token")
        .read_text()
        .strip()
    )
    if len(token) < 32:
        raise ValueError("Invalid spool caller")
    config = repo.config["logSpool"]
    response = httpx.get(
        config["readerURL"] + path,
        headers={"X-repokiln-Caller": token},
        timeout=5,
        follow_redirects=False,
    )
    if response.status_code == 404:
        return None
    response.raise_for_status()
    if len(response.content) > 4194304:
        raise ValueError("Spool response too large")
    return response.json()


def collect(controller, attempt_id, terminal):
    with controller.sessions() as db:
        attempt = db.get(Attempt, attempt_id)
        run = db.get(Run, attempt.run_id)
        repo = db.get(Repository, run.repository_id)
        cursor = attempt.spool_cursor
        pod = attempt.pod_uid
    body = request(
        controller, repo, "/pods/" + str(uuid.UUID(pod)) + "?after=" + str(cursor)
    )
    if body is None:
        with controller.sessions.begin() as db:
            attempt = db.get(Attempt, attempt_id)
            if attempt.log_status != "complete":
                attempt.log_status = "unavailable"
        return
    with controller.sessions.begin() as db:
        attempt = db.get(Attempt, attempt_id)
        receipts = dict(attempt.spool_receipts)
        for chunk in body["chunks"]:
            sequence = int(chunk["sequence"])
            if sequence <= attempt.spool_cursor:
                continue
            if sequence != attempt.spool_cursor + 1:
                attempt.log_status = "partial"
                return
            content = chunk["content"]
            if len(content.encode()) > 262144 or not hmac.compare_digest(
                hashlib.sha256(content.encode()).hexdigest(), chunk["sha256"]
            ):
                raise ValueError("Spool integrity check failed")
            from .redaction import redact

            clean = redact(content).encode()
            db.add(
                LogChunk(
                    attempt_id=attempt.id,
                    content="",
                    compressed=zlib.compress(clean),
                    checksum=hashlib.sha256(clean).hexdigest(),
                )
            )
            receipts[str(sequence)] = chunk["sha256"]
            attempt.spool_cursor = sequence
            for line in content.splitlines():
                if " REPOKILN_EVENT " in line:
                    try:
                        event = json.loads(line.split(" REPOKILN_EVENT ", 1)[1])
                        if event.get("version") == 1:
                            db.get(Run, attempt.run_id).progress = {
                                key: event[key]
                                for key in (
                                    "version",
                                    "stage",
                                    "status",
                                    "timestamp",
                                    "packages_processed",
                                    "packages_total",
                                    "bytes_verified",
                                    "retention",
                                    "validation",
                                )
                                if key in event
                            }
                            if event.get("stage") == "publication" and event.get(
                                "status"
                            ) in ("promoted", "succeeded"):
                                from .controller import publication_promoted

                                publication_promoted(
                                    db, db.get(Run, attempt.run_id), now()
                                )
                            db.add(
                                Event(
                                    run_id=attempt.run_id,
                                    state="progress",
                                    detail=json.dumps(
                                        db.get(Run, attempt.run_id).progress
                                    )[:65536],
                                )
                            )
                    except ValueError:
                        pass
        attempt.spool_receipts = receipts
        status = body["status"]
        complete = (
            bool(status.get("complete"))
            and attempt.spool_cursor == status["last_sequence"]
        )
        attempt.log_status = (
            "complete"
            if complete and terminal
            else ("partial" if terminal else "streaming")
        )
        ack = {"pod_uid": pod, "receipts": receipts}
    # The transaction above commits before a cleanup Job can delete any chunk.
    if terminal and (complete or status.get("error")) and ack["receipts"]:
        cleanup(controller, repo, ack)


def cleanup(controller, repo, ack):
    name = "spool-gc-" + str(uuid.UUID(ack["pod_uid"]))
    if controller.kube.job(name):
        return
    labels = {
        "app.kubernetes.io/instance": controller.settings.release,
        "repokiln-repository": repo.name,
        "repokiln-kind": "maintenance",
        "repokiln-run-id": ack["pod_uid"],
    }
    controller.kube.ensure_manifest(name + "-manifest", ack, labels)
    cron = controller.kube.cron(repo.config["logSpool"]["cleanupCron"])
    spec = deepcopy(cron["spec"]["jobTemplate"]["spec"])
    spec.setdefault("ttlSecondsAfterFinished", 600)
    pod = spec["template"]["spec"]
    pod.setdefault("volumes", []).append(
        {"name": "publication", "configMap": {"name": name + "-manifest"}}
    )
    pod["containers"][0].setdefault("volumeMounts", []).append(
        {"name": "publication", "mountPath": "/publication", "readOnly": True}
    )
    controller.kube.create_job(
        {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {"name": name, "labels": labels},
            "spec": spec,
        }
    )


def recover(controller):
    with controller.sessions() as db:
        repositories = db.scalars(
            select(Repository).where(Repository.archived.is_(False))
        ).all()
    for repo in repositories:
        if not repo.config.get("logSpool", {}).get("enabled"):
            continue
        try:
            inventory = request(controller, repo, "/inventory")
            for entry in inventory.get("items", []):
                pod = str(uuid.UUID(entry["pod_uid"]))
                with controller.sessions.begin() as db:
                    attempt = db.scalar(select(Attempt).where(Attempt.pod_uid == pod))
                    if not attempt:
                        status = entry["status"]
                        job_uid = status.get("job_uid")
                        run = (
                            db.scalar(select(Run).where(Run.job_uid == job_uid))
                            if job_uid
                            else None
                        )
                        if not run:
                            run = Run(
                                repository_id=repo.id,
                                job_uid=job_uid,
                                job_name=status.get("job_name"),
                                origin="external",
                                state="unknown",
                                reason="Logs recovered from persistent spool; Kubernetes final result unavailable",
                                finished_at=now(),
                                config_hash=repo.config_hash,
                                snapshot=repo.config,
                            )
                            db.add(run)
                            db.flush()
                        attempt = Attempt(
                            run_id=run.id,
                            pod_uid=pod,
                            pod_name="recovered-" + pod,
                            state="Unknown",
                            log_status="partial",
                        )
                        db.add(attempt)
                        db.flush()
                    identifier = attempt.id
                collect(controller, identifier, bool(entry["status"].get("complete")))
        except Exception:
            # Keep files for another recovery cycle, never block unrelated repos.
            continue
