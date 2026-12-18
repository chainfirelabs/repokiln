import os
from pathlib import Path
import sys

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repokiln_app.api import create_app
from repokiln_app.auth import Identity
from repokiln_app.db import database
from repokiln_app.settings import Settings


@pytest.fixture(scope="session")
def settings():
    url = os.environ.get("TEST_DATABASE_URL")
    if not url:
        pytest.skip("Set TEST_DATABASE_URL to an isolated PostgreSQL database")
    # Never run destructive integration fixtures against the application DB.
    if "test" not in url.rsplit("/", 1)[-1]:
        raise RuntimeError("Integration database name must contain test")
    os.environ["DATABASE_URL"] = url
    return Settings(
        database_url=url,
        oidc_enabled=True,
        local_admin_enabled=False,
        public_url="https://repokiln.example.com",
        oidc_issuer="https://idp.example.com/",
        oidc_client_id="web-client",
        oidc_client_secret="test-only-oidc-placeholder",
        session_secret="test-only-session-secret-at-least-32-characters",
        notification_url="",
        notification_token="",
        role_bindings={
            "ops": {"role": "operator", "repositories": ["*"]},
            "readers": {"role": "viewer", "repositories": ["debian-13"]},
            "admins": {"role": "administrator", "repositories": ["*"]},
        },
    )


@pytest.fixture(scope="session")
def factory(settings):
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.upgrade(config, "head")
    engine, sessions = database(settings.database_url)
    yield sessions
    engine.dispose()


@pytest.fixture(autouse=True)
def clean(factory):
    with factory.begin() as db:
        db.execute(
            text(
                "TRUNCATE api_keys, replication_peers, local_administrator, users, installations, storage_targets, credentials, repositories, runs, attempts, log_chunks, run_events, browser_sessions, audit_events, controller_state, storage_samples CASCADE"
            )
        )


@pytest.fixture
def app(settings):
    return create_app(settings)


@pytest.fixture
def client(app, settings):
    app.state.authenticate = lambda request: Identity(
        "https://idp.example.com/|operator", "Operator", ["ops"], settings.role_bindings
    )
    with TestClient(app, base_url=settings.public_url) as client:
        yield client


@pytest.fixture
def catalog():
    return {
        "id": "debian-13",
        "name": "debian-13",
        "type": "apt",
        "cronJob": "repokiln-debian-13",
        "url": "https://debian.example.com",
        "schedule": "0 */6 * * *",
        "timeZone": "Etc/UTC",
        "suspend": False,
        "manualTriggerEnabled": True,
        "storage": {
            "type": "nfs",
            "subPath": "debian-13",
            "nfs": {"server": "nfs.example.com", "path": "/repo"},
        },
        "retention": {"enabled": False},
        "configHash": "a" * 64,
        "chartVersion": "0.6.0",
        "workerImage": "registry.example.com/repokiln:0.7.0",
    }
