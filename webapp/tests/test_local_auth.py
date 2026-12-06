from dataclasses import replace
from datetime import timedelta
from fastapi.testclient import TestClient
from sqlalchemy import select
import pytest

from repokiln_app.api import create_app
from repokiln_app.auth import Authentication
from repokiln_app.db import LocalAdministrator, BrowserSession, Audit, now
from repokiln_app.local_auth import bootstrap, verify, reset_password

BOOTSTRAP = "initial-fixture-password-123"
CHANGED = "changed-fixture-password-456"


def configuration(settings, **kwargs):
    return replace(
        settings,
        oidc_enabled=False,
        local_admin_enabled=True,
        local_admin_password=BOOTSTRAP,
        oidc_issuer="",
        oidc_client_id="",
        oidc_client_secret="",
        role_bindings={},
        **kwargs,
    )


def sign_in(client, settings, password=BOOTSTRAP):
    return client.post(
        "/auth/local/login",
        headers={"Origin": settings.public_url},
        json={"username": "admin", "password": password},
    )


def test_local_only_bootstrap_change_password_and_session_rotation(settings, factory):
    config = configuration(settings)
    app = create_app(config)
    with TestClient(app, base_url=config.public_url) as client:
        assert client.get("/auth/options").json() == {
            "localEnabled": True,
            "oidcEnabled": False,
        }
        assert client.get("/auth/login").status_code == 404
        assert client.get("/auth/callback").status_code == 404
        assert client.get("/api/v1/me").status_code == 401
        assert (
            client.post(
                "/auth/local/login", json={"username": "admin", "password": BOOTSTRAP}
            ).status_code
            == 403
        )
        response = sign_in(client, config)
        assert response.status_code == 200, response.text
        assert all(
            value in response.headers["set-cookie"]
            for value in ("Secure", "HttpOnly", "SameSite=lax")
        )
        old_cookie = client.cookies.get("__Host-repokiln")
        me = client.get("/api/v1/me").json()
        assert me["auth_method"] == "local" and me["must_change_password"]
        assert me["roles"] == ["administrator"]
        assert client.get("/api/v1/repositories").status_code == 403
        body = {"current_password": BOOTSTRAP, "new_password": CHANGED}
        assert client.post("/auth/local/password", json=body).status_code == 403
        response = client.post(
            "/auth/local/password",
            json=body,
            headers={"Origin": config.public_url, "X-CSRF-Token": me["csrf"]},
        )
        assert response.status_code == 200, response.text
        assert client.cookies.get("__Host-repokiln") != old_cookie
        assert not client.get("/api/v1/me").json()["must_change_password"]
        assert client.get("/api/v1/repositories").status_code == 200
        with TestClient(app, base_url=config.public_url) as old:
            old.cookies.set("__Host-repokiln", old_cookie)
            assert old.get("/api/v1/me").status_code == 401
        assert sign_in(client, config).status_code == 401
        assert sign_in(client, config, CHANGED).status_code == 200
        with factory() as db:
            account = db.get(LocalAdministrator, "administrator")
            assert verify(CHANGED, account.password_hash)
            assert (
                CHANGED not in account.password_hash
                and BOOTSTRAP not in account.password_hash
            )
            assert CHANGED not in str([row.result for row in db.scalars(select(Audit))])
        bootstrap(
            replace(config, local_admin_password="another-bootstrap-password"), factory
        )
        assert sign_in(client, config, CHANGED).status_code == 200
        config.local_admin_enabled = False
        assert client.get("/api/v1/me").status_code == 401
        assert sign_in(client, config, CHANGED).status_code == 404


def test_login_budget_is_shared_but_other_clients_can_still_sign_in(settings, factory):
    config = configuration(settings)
    with (
        TestClient(
            create_app(config), base_url=config.public_url, client=("192.0.2.1", 50000)
        ) as one,
        TestClient(
            create_app(config), base_url=config.public_url, client=("192.0.2.1", 50001)
        ) as same,
        TestClient(
            create_app(config), base_url=config.public_url, client=("192.0.2.2", 50002)
        ) as other,
    ):
        for _ in range(10):
            assert sign_in(one, config, "wrong").status_code == 401
        assert sign_in(same, config).status_code == 429
        assert sign_in(other, config).status_code == 200
        with factory() as db:
            assert db.get(LocalAdministrator, "administrator").locked_until is None


def test_optional_modes_and_validation_errors_do_not_echo_secrets(settings, factory):
    config = configuration(settings)
    with TestClient(create_app(config), base_url=config.public_url) as client:
        too_long = "secret-fixture-" * 100
        response = client.post(
            "/auth/local/login",
            headers={"Origin": config.public_url},
            json={"username": "admin", "password": too_long},
        )
        assert response.status_code == 422 and too_long not in response.text
    with pytest.raises(ValueError, match="Enable local"):
        replace(config, local_admin_enabled=False).validate(api=True)
    # OIDC-only remains valid without bootstrap credentials.
    replace(settings, local_admin_enabled=False, oidc_enabled=True).validate(api=True)
    config.local_admin_enabled = False
    with pytest.raises(Exception) as rejected:
        Authentication(config, factory).bearer("idp-token-with-oidc-disabled")
    assert rejected.value.status_code == 401


def test_recovery_revokes_sessions_and_requires_password_change(settings, factory):
    config = configuration(settings)
    with TestClient(create_app(config), base_url=config.public_url) as client:
        assert sign_in(client, config).status_code == 200
        reset_password(factory, CHANGED)
        assert client.get("/api/v1/me").status_code == 401
        with factory() as db:
            assert not db.scalars(select(BrowserSession)).all()
        assert sign_in(client, config, CHANGED).status_code == 200
        assert client.get("/api/v1/me").json()["must_change_password"]


def test_upgrade_preserves_existing_oidc_sessions_and_history(settings, factory):
    from pathlib import Path
    from alembic import command
    from alembic.config import Config
    from repokiln_app.db import Repository

    migration = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    command.downgrade(migration, "0002")
    try:
        with factory.begin() as db:
            db.add(
                BrowserSession(
                    digest="a" * 64,
                    subject="https://idp.example.com/|existing",
                    name="Existing OIDC user",
                    groups=["ops"],
                    csrf="fixture",
                    expires_at=now() + timedelta(hours=1),
                )
            )
            db.add(
                Repository(
                    id="b" * 36,
                    key="existing",
                    name="existing",
                    kind="apt",
                    config={},
                    config_hash="b" * 64,
                )
            )
    finally:
        command.upgrade(migration, "head")
    with factory() as db:
        assert db.get(BrowserSession, "a" * 64).name == "Existing OIDC user"
        assert db.get(Repository, "b" * 36).key == "existing"
        assert db.get(LocalAdministrator, "administrator") is None


def test_short_bootstrap_password_requires_explicit_test_opt_in(settings, factory):
    config = replace(configuration(settings), local_admin_password="admin")
    with pytest.raises(ValueError, match="16"):
        config.validate(api=True)
    config.local_admin_allow_insecure_bootstrap_password = True
    with TestClient(create_app(config), base_url=config.public_url) as client:
        assert sign_in(client, config, "admin").status_code == 200
        assert client.get("/api/v1/me").json()["must_change_password"]
        assert client.get("/api/v1/repositories").status_code == 403
        me = client.get("/api/v1/me").json()
        assert (
            client.post(
                "/auth/local/password",
                headers={"Origin": config.public_url, "X-CSRF-Token": me["csrf"]},
                json={"current_password": "admin", "new_password": "short"},
            ).status_code
            == 422
        )
