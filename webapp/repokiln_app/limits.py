import hashlib
from datetime import timedelta
from fastapi import HTTPException
from sqlalchemy import func, select, text
from .db import Audit, now


def mutation(db, actor, limit=30):
    # A transaction-scoped actor lock makes the budget consistent across replicas.
    key = int.from_bytes(
        hashlib.sha256(("rate:" + actor).encode()).digest()[:8], signed=True
    )
    db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    count = db.scalar(
        select(func.count())
        .select_from(Audit)
        .where(Audit.actor == actor, Audit.created_at > now() - timedelta(minutes=1))
    )
    if count >= limit:
        raise HTTPException(
            429, "Mutation rate limit exceeded", headers={"Retry-After": "60"}
        )
