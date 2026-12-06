"""Batched dashboard reads: query count is independent of repository count."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import distinct_on

from .db import ACTIVE, EndpointObservation, Run, StorageSample, now


def latest(db, model, columns, timestamp, where):
    return db.scalars(
        select(model)
        .where(where)
        .ext(distinct_on(*columns))
        .order_by(*columns, timestamp.desc(), model.id.desc())
    ).all()


def storage_rows(db, ids):
    if not ids:
        return {}, {}
    columns = (StorageSample.repository_id, StorageSample.mode)
    condition = StorageSample.repository_id.in_(ids)
    current = latest(db, StorageSample, columns, StorageSample.measured_at, condition)
    good = latest(
        db,
        StorageSample,
        columns,
        StorageSample.measured_at,
        condition & (StorageSample.data["status"].as_string() == "complete"),
    )
    return (
        {(s.repository_id, s.mode): s for s in current},
        {(s.repository_id, s.mode): s for s in good},
    )


def storage_view(repo, rows, public):
    current, good = rows
    result = {}
    for mode in ("capacity", "usage"):
        last = current.get((repo.id, mode))
        if last:
            best = good.get((repo.id, mode)) or last
            sample = public(best)
            sample["data"] = {
                **sample["data"],
                "last_observation_status": last.data.get("status"),
                "last_observation_at": last.measured_at.isoformat(),
                "stale": now() - best.measured_at
                > timedelta(minutes=15 if mode == "capacity" else 120),
            }
            result[mode] = sample
    return result


def summarize(db, repositories, settings, public):
    ids = [r.id for r in repositories]
    if not ids:
        return {}
    base = Run.repository_id.in_(ids)
    rules = {
        "latest": (
            base & Run.operation.in_(("sync", "publish", "replicate")),
            Run.requested_at,
        ),
        "active": (base & Run.state.in_(ACTIVE), Run.requested_at),
        "successful": (base & (Run.state == "succeeded"), Run.finished_at),
        "validation": (
            base
            & (Run.operation == "validate")
            & Run.state.in_(("succeeded", "failed")),
            Run.finished_at,
        ),
    }
    runs = {
        key: {
            r.repository_id: r
            for r in latest(db, Run, (Run.repository_id,), timestamp, condition)
        }
        for key, (condition, timestamp) in rules.items()
    }
    observations = {
        o.repository_id: o
        for o in db.scalars(
            select(EndpointObservation).where(
                EndpointObservation.repository_id.in_(ids)
            )
        )
    }
    storage = storage_rows(db, ids)
    result = {}
    for repo in repositories:
        row = public(repo)
        active, recent = runs["active"].get(repo.id), runs["latest"].get(repo.id)
        successful = runs["successful"].get(repo.id)
        validation = runs["validation"].get(repo.id)
        observation = observations.get(repo.id)
        row.update(
            category=repo.config.get("category", ""),
            observation_stale=now() - repo.observed_at
            > timedelta(seconds=settings.stale_seconds),
            active_run=public(active) if active else None,
            latest_run=public(recent) if recent else None,
            content_status="initial_sync_incomplete"
            if not repo.last_success
            else (
                "stale"
                if now() - repo.last_success
                > timedelta(hours=repo.config.get("staleAfterHours", 24))
                else "previous_sync_succeeded"
            ),
            publication_consistency="not_verified",
            http_health="not_measured",
            configuration_pending=not successful
            or successful.config_hash != repo.config_hash,
            validation=public(validation) if validation else None,
            storage=storage_view(repo, storage, public),
        )
        if observation:
            row["http_health"] = (
                observation.status
                if now() - observation.observed_at < timedelta(seconds=120)
                else "stale"
            )
            row["http_observed_at"] = observation.observed_at
        if (
            validation
            and validation.progress.get("validation", {}).get("status")
            == "references_checked"
            and validation.config_hash == repo.config_hash
        ):
            row["publication_consistency"] = (
                "references_checked_at_" + validation.finished_at.isoformat()
            )
        result[repo.id] = row
    return result
