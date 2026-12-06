"""Deduplicated incidents; webhook failure never changes repository Job results."""

from datetime import timedelta
import hashlib
import hmac
import json
import logging
import time

import httpx
from sqlalchemy import select, func
from .db import ACTIVE, Incident, LogChunk, Attempt, Repository, Run, StorageSample, now


def evaluate(sessions, settings):
    with sessions.begin() as db:
        for repo in db.scalars(select(Repository)).all():
            latest = db.scalar(
                select(Run)
                .where(Run.repository_id == repo.id)
                .order_by(Run.requested_at.desc())
                .limit(1)
            )
            capacity = db.scalar(
                select(StorageSample)
                .where(
                    StorageSample.repository_id == repo.id,
                    StorageSample.mode == "capacity",
                    StorageSample.data["status"].as_string() == "complete",
                )
                .order_by(StorageSample.measured_at.desc())
                .limit(1)
            )
            conditions = {}
            if not repo.archived:
                completed = db.scalar(
                    select(Run)
                    .where(
                        Run.repository_id == repo.id,
                        Run.state.in_(("failed", "succeeded")),
                        Run.operation.in_(("sync", "publish")),
                    )
                    .order_by(Run.requested_at.desc())
                    .limit(1)
                )
                if completed and completed.state == "failed":
                    conditions["sync_failed"] = "Latest operation failed"
                if repo.last_success and now() - repo.last_success > timedelta(
                    hours=repo.config.get("staleAfterHours", 24)
                ):
                    conditions["mirror_stale"] = (
                        "Last successful operation is older than the freshness threshold"
                    )
                if latest and latest.state in ACTIVE:
                    activity = (
                        db.scalar(
                            select(func.max(LogChunk.created_at))
                            .join(Attempt)
                            .where(Attempt.run_id == latest.id)
                        )
                        or latest.requested_at
                    )
                    if now() - activity > timedelta(minutes=settings.stalled_minutes):
                        conditions["sync_stalled"] = (
                            "No collected log activity within the configured interval"
                        )
                if capacity and now() - capacity.measured_at < timedelta(minutes=15):
                    values = capacity.data.get("capacity", {})
                    if (
                        values.get("total", 0) > 0
                        and values.get("available", 0) / values["total"]
                        < settings.low_space_percent / 100
                    ):
                        conditions["low_storage"] = (
                            "Client-visible available space is below the configured threshold"
                        )
            existing = db.scalars(
                select(Incident).where(
                    Incident.repository_id == repo.id, Incident.state == "open"
                )
            ).all()
            by_category = {incident.category: incident for incident in existing}
            for category, detail in conditions.items():
                if category not in by_category:
                    db.add(
                        Incident(
                            repository_id=repo.id,
                            category=category,
                            detail=detail,
                            state="open",
                        )
                    )
            for incident in existing:
                if incident.category not in conditions:
                    incident.state = "resolved"
                    incident.resolved_at = now()
                    incident.retry_after = None
                    incident.delivery_attempts = 0
    if not settings.notification_url:
        return
    if not settings.notification_url.startswith("https://"):
        logging.getLogger(__name__).warning(
            "Notification delivery disabled: endpoint requires HTTPS"
        )
        return
    with sessions() as db:
        pending = [
            row.id
            for row in db.scalars(
                select(Incident).where(
                    (Incident.delivered_state.is_(None))
                    | (Incident.delivered_state != Incident.state)
                )
            ).all()
            if row.retry_after is None or row.retry_after <= now()
        ][:20]
    deadline = time.monotonic() + 8
    for identifier in pending:
        if time.monotonic() > deadline:
            break
        with sessions() as db:
            row = db.get(Incident, identifier)
            state = row.state
            body = json.dumps(
                {
                    "incident": row.id,
                    "repository": row.repository_id,
                    "category": row.category,
                    "state": state,
                    "detail": row.detail,
                },
                sort_keys=True,
            ).encode()
        succeeded = False
        try:
            signature = hmac.new(
                settings.notification_token.encode(), body, hashlib.sha256
            ).hexdigest()
            response = httpx.post(
                settings.notification_url,
                content=body,
                timeout=5,
                follow_redirects=False,
                headers={
                    "Content-Type": "application/json",
                    "X-repokiln-Signature": "sha256=" + signature,
                },
            )
            succeeded = 200 <= response.status_code < 300
        except Exception:
            pass
        with sessions.begin() as db:
            row = db.get(Incident, identifier)
            row.delivery_attempts += 1
            if succeeded:
                row.delivered_state = state
            else:
                row.retry_after = now() + timedelta(
                    seconds=min(3600, 30 * 2 ** min(row.delivery_attempts, 7))
                )
