from copy import deepcopy
from datetime import timedelta
import hashlib
import posixpath
from sqlalchemy import select
from .db import Repository, Run, StorageSample, now


def target_key(repo, namespace):
    storage = repo.config["storage"]
    if storage.get("capacityGroup"):
        return "group|" + namespace + "|" + storage["capacityGroup"]
    if storage["type"] == "nfs":
        return (
            "nfs|"
            + storage["nfs"]["server"].lower()
            + "|"
            + posixpath.normpath(storage["nfs"]["path"])
        )
    return "pvc|" + namespace + "|" + storage["claim"]


def target_id(repo, namespace):
    return hashlib.sha256(target_key(repo, namespace).encode()).hexdigest()[:32]


def dispatch(controller, jobs):
    with controller.sessions() as db:
        repositories = db.scalars(
            select(Repository).where(Repository.archived.is_(False))
        ).all()
        due = []
        for repo in repositories:
            config = repo.config.get("measurements", {})
            if not config.get("enabled"):
                continue
            latest_run = db.scalar(
                select(Run)
                .where(
                    Run.repository_id == repo.id,
                    Run.state.in_(("succeeded", "failed")),
                    Run.operation.in_(("sync", "publish", "replicate")),
                )
                .order_by(Run.finished_at.desc())
                .limit(1)
            )
            for mode in ("capacity", "usage"):
                sample = db.scalar(
                    select(StorageSample)
                    .where(
                        StorageSample.repository_id == repo.id,
                        StorageSample.mode == mode,
                    )
                    .order_by(StorageSample.measured_at.desc())
                    .limit(1)
                )
                interval = config.get(
                    mode + "Seconds", 300 if mode == "capacity" else 3600
                )
                due_after = latest_run.finished_at if latest_run else None
                if (
                    sample
                    and now() - sample.measured_at < timedelta(seconds=interval)
                    and (not due_after or sample.measured_at >= due_after)
                ):
                    continue
                target = target_id(repo, controller.settings.namespace)
                # Full scans serialize across the configured shared capacity group.
                active = [
                    job
                    for job in jobs
                    if job["metadata"].get("labels", {}).get("repokiln-storage-target")
                    == target
                    and not any(
                        value.get("status") == "True"
                        and value.get("type") in ("Complete", "Failed")
                        for value in job.get("status", {}).get("conditions", [])
                    )
                ]
                if mode == "usage" and any(
                    job["metadata"].get("labels", {}).get("repokiln-measurement-mode")
                    == "usage"
                    for job in active
                ):
                    continue
                bucket = int(now().timestamp()) // interval
                discriminator = (
                    (latest_run.id if latest_run else "")
                    if due_after and (not sample or sample.measured_at < due_after)
                    else str(bucket)
                )
                name = (
                    "measure-"
                    + mode
                    + "-"
                    + hashlib.sha256(
                        (repo.id + mode + discriminator).encode()
                    ).hexdigest()[:24]
                )
                if any(job["metadata"]["name"] == name for job in jobs):
                    continue
                due.append((repo, mode, target, name))
    active_count = sum(
        1
        for job in jobs
        if job["metadata"].get("labels", {}).get("repokiln-kind") == "measurement"
        and not any(
            value.get("status") == "True"
            and value.get("type") in ("Complete", "Failed")
            for value in job.get("status", {}).get("conditions", [])
        )
    )
    launched = set()
    for repo, mode, target, name in due:
        if active_count >= 4:
            break
        if mode == "usage" and target in launched:
            continue
        cron = controller.kube.cron(repo.config["measurements"][mode + "Cron"])
        spec = deepcopy(cron["spec"]["jobTemplate"]["spec"])
        spec.setdefault("ttlSecondsAfterFinished", 600)
        labels = {
            **cron["spec"]["jobTemplate"]["metadata"]["labels"],
            "repokiln-storage-target": target,
            "repokiln-measurement-mode": mode,
        }
        controller.kube.create_job(
            {
                "apiVersion": "batch/v1",
                "kind": "Job",
                "metadata": {"name": name, "labels": labels},
                "spec": spec,
            }
        )
        active_count += 1
        if mode == "usage":
            launched.add(target)
