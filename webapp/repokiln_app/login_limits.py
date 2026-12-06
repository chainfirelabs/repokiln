"""Persistent client budgets; forwarded addresses require explicitly trusted proxies."""

import hashlib
import hmac
import ipaddress

from fastapi import HTTPException
from sqlalchemy import func, select, text

from .db import Audit


def client_address(request, settings):
    direct = request.client.host if request.client else "unknown"
    networks = [ipaddress.ip_network(item) for item in settings.trusted_proxy_cidrs]
    try:
        address = ipaddress.ip_address(direct)
        if not any(address in network for network in networks):
            return direct
        chain = request.headers.get("x-forwarded-for", "").split(",")
        if len(chain) > 16:
            return direct
        for value in reversed(chain):
            if not any(address in network for network in networks):
                break
            address = ipaddress.ip_address(value.strip())
        return str(address)
    except ValueError:
        return direct


def reserve(sessions, request, settings):
    client = client_address(request, settings)
    key = hmac.new(
        settings.session_secret.encode(), client.encode(), hashlib.sha256
    ).hexdigest()
    actor = "login-client:" + key
    lock = int.from_bytes(hashlib.sha256(actor.encode()).digest()[:8], signed=True)
    with sessions.begin() as db:
        if not db.scalar(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": lock}):
            raise HTTPException(429, "Login client busy", headers={"Retry-After": "2"})
        attempts = db.scalar(
            select(func.count())
            .select_from(Audit)
            .where(
                Audit.actor == actor, Audit.created_at > func.now() - text("INTERVAL '1 minute'")
            )
        )
        if attempts >= 10:
            raise HTTPException(
                429, "Login client rate limit reached", headers={"Retry-After": "60"}
            )
        db.add(Audit(actor=actor, action="local.login.attempt", result="reserved", created_at=func.now()))
