from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import urlsplit
import httpx
from sqlalchemy import select
from .db import EndpointObservation, Repository, now


def probe(sessions):
    with sessions() as db:
        due = []
        for repo in db.scalars(
            select(Repository).where(Repository.archived.is_(False))
        ).all():
            old = db.get(EndpointObservation, repo.id)
            if not old or now() - old.observed_at > timedelta(seconds=60):
                due.append(
                    (
                        old.observed_at.timestamp() if old else 0,
                        repo.id,
                        repo.config["url"],
                    )
                )
        due.sort()

    def check(item):
        _, identifier, url = item
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            return identifier, "invalid_endpoint", None
        try:
            response = httpx.get(
                url.rstrip("/") + "/healthz", timeout=3, follow_redirects=False
            )
            status = (
                "reachable"
                if response.status_code == 200
                else (
                    "protected_or_redirected"
                    if response.status_code in (301, 302, 303, 307, 308, 401, 403)
                    else "http_error"
                )
            )
            return identifier, status, response.status_code
        except Exception:
            return identifier, "unreachable", None

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(check, due[:8]))
    with sessions.begin() as db:
        for identifier, status, http_status in results:
            row = db.get(EndpointObservation, identifier)
            if row:
                row.status = status
                row.http_status = http_status
                row.observed_at = now()
            else:
                db.add(
                    EndpointObservation(
                        repository_id=identifier, status=status, http_status=http_status
                    )
                )
