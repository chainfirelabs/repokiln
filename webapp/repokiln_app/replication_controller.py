"""Local Job orchestration and replica outbound connection; no cross-cluster RBAC."""

from datetime import timedelta
import logging
import threading

import httpx
from sqlalchemy import select

from .db import ACTIVE, Repository, ReplicationPeer, ReplicationState, Run, now

LOG = logging.getLogger(__name__)


def schedule(controller):
    role = controller.settings.replication_role
    if role == "standalone":
        return
    with controller.sessions.begin() as db:
        active_count = len(
            db.scalars(
                select(Run.id).where(
                    Run.operation.in_(("snapshot", "replicate")), Run.state.in_(ACTIVE)
                )
            ).all()
        )
        for repo in db.scalars(
            select(Repository).where(Repository.archived.is_(False)).with_for_update()
        ):
            if active_count >= controller.settings.replication_concurrency:
                break
            policy = repo.config.get("replication", {})
            if repo.conflict or not policy.get("cronJob"):
                continue
            if db.scalar(
                select(Run.id)
                .where(Run.repository_id == repo.id, Run.state.in_(ACTIVE))
                .limit(1)
            ):
                continue
            previous = db.scalar(
                select(Run)
                .where(
                    Run.repository_id == repo.id,
                    Run.operation.in_(("snapshot", "replicate")),
                )
                .order_by(Run.requested_at.desc())
                .limit(1)
            )
            if (
                previous
                and previous.state != "succeeded"
                and now() - previous.requested_at < timedelta(minutes=2)
            ):
                continue
            payload = {}
            if role == "primary" and policy.get("export"):
                peers = db.scalars(
                    select(ReplicationPeer).where(ReplicationPeer.enabled.is_(True))
                ).all()
                if not any(repo.id in p.assignments for p in peers):
                    continue
                source = db.scalar(
                    select(Run)
                    .where(
                        Run.repository_id == repo.id,
                        Run.operation.in_(("sync", "publish")),
                        Run.state == "succeeded",
                        Run.config_hash == repo.config_hash,
                    )
                    .order_by(Run.finished_at.desc())
                    .limit(1)
                )
                if not source:
                    continue
                if (
                    previous
                    and previous.state == "succeeded"
                    and previous.payload.get("sourceRun") == source.id
                ):
                    continue
                payload = {"sourceRun": source.id}
                operation = "snapshot"
            elif role == "replica" and policy.get("source"):
                state = db.get(ReplicationState, repo.id)
                if not state or not state.desired.get("generation"):
                    continue
                if state.desired.get("private") and not repo.config.get(
                    "access", {}
                ).get("enabled"):
                    continue
                if previous and previous.state == "succeeded":
                    state.applied = previous.payload.get("generation")
                if state.applied == state.desired["generation"]:
                    continue
                payload = {k: state.desired[k] for k in ("generation", "repository")}
                operation = "replicate"
            else:
                continue
            active_count += 1
            db.add(
                Run(
                    repository_id=repo.id,
                    state="requested",
                    operation=operation,
                    origin="replication",
                    actor="replication-controller",
                    config_hash=repo.config_hash,
                    snapshot=repo.config,
                    payload=payload,
                )
            )


def connect(settings, sessions, stop):
    """One long-poll client per controller; heartbeat continues during transfer Jobs."""
    delay = 1
    with httpx.Client(
        timeout=40,
        trust_env=False,
        follow_redirects=False,
        verify=settings.replication_ca or True,
    ) as http:
        headers = {
            "Authorization": "Bearer rpl_"
            + settings.replication_peer
            + "."
            + settings.replication_token
        }
        while not stop.is_set():
            try:
                with sessions() as db:
                    repos = [
                        r
                        for r in db.scalars(
                            select(Repository).where(Repository.archived.is_(False))
                        )
                        if r.config.get("replication", {}).get("source")
                    ]
                    slots = [
                        {
                            "source": r.config["replication"]["source"],
                            "kind": r.kind,
                            "protected": bool(
                                r.config.get("access", {}).get("enabled")
                            ),
                        }
                        for r in repos
                    ]
                    reports = {}
                    for repo in repos:
                        latest = db.scalar(
                            select(Run)
                            .where(
                                Run.repository_id == repo.id,
                                Run.operation == "replicate",
                            )
                            .order_by(Run.requested_at.desc())
                            .limit(1)
                        )
                        state = db.get(ReplicationState, repo.id)
                        if latest:
                            reports[repo.config["replication"]["source"]] = {
                                "state": latest.state,
                                "applied": state.applied if state else None,
                                "run": latest.id,
                                "files": latest.progress.get("files"),
                                "bytes": latest.progress.get("bytes"),
                                "error": latest.reason
                                if latest.state not in ACTIVE
                                else None,
                            }
                response = http.post(
                    settings.replication_primary + "/api/v1/replication/contact",
                    headers=headers,
                    json={
                        "protocol": 1,
                        "slots": slots,
                        "reports": reports,
                        "public_url": settings.public_url,
                    },
                )
                response.raise_for_status()
                catalog = response.json()
                if catalog.get("protocol") != 1:
                    raise ValueError("Incompatible primary protocol")
                with sessions.begin() as db:
                    selected = {i["source"]: i for i in catalog["items"]}
                    for repo in repos:
                        state = db.get(ReplicationState, repo.id)
                        if not state:
                            state = ReplicationState(repository_id=repo.id)
                            db.add(state)
                        desired = selected.get(repo.config["replication"]["source"], {})
                        if desired and (
                            desired["kind"] != repo.kind
                            or (
                                desired["private"]
                                and not repo.config.get("access", {}).get("enabled")
                            )
                        ):
                            desired = {}
                        state.desired, state.observed_at, state.last_error = (
                            desired,
                            now(),
                            None,
                        )
                response = http.get(
                    settings.replication_primary + "/api/v1/replication/changes",
                    headers=headers,
                    params={"cursor": catalog["cursor"], "wait": 25},
                )
                response.raise_for_status()
                delay = 1
            except Exception:
                LOG.warning(
                    "Replication primary contact failed; retrying in %s seconds", delay
                )
                try:
                    with sessions.begin() as db:
                        for state in db.scalars(select(ReplicationState)):
                            state.last_error = (
                                "Primary connection/authentication unavailable"
                            )
                except Exception:
                    pass  # Database outage must not permanently stop reconnection.
                stop.wait(delay)
                delay = min(delay * 2, 30)
            # Even an empty or rapidly changing catalog cannot cause a tight loop.
            stop.wait(1)


def start(settings, sessions):
    if settings.replication_role != "replica":
        return None
    stop = threading.Event()
    thread = threading.Thread(
        target=connect, args=(settings, sessions, stop), daemon=True
    )
    thread.start()
    return stop
