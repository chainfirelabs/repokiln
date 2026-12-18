from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from repokiln_app.api import create_app
from repokiln_app.api_keys import LAST_USED_RESOLUTION
from repokiln_app.auth import Identity
from repokiln_app.db import ApiKey, Audit, Run, now
from repokiln_app.local_auth import reset_password
from sqlalchemy import select, update
from test_application import observer
from test_local_auth import BOOTSTRAP, CHANGED, configuration, sign_in


def person(settings, groups, subject="https://idp.example.com/|alice", name="Alice"):
    return Identity(subject, name, groups, settings.role_bindings, interactive=True)


@pytest.fixture
def session_app(settings):
    """An app whose browser session is swappable; bearer tokens use real checks."""
    app = create_app(settings)
    real = app.state.authenticate
    state = {"identity": None}

    def authenticate(request):
        if request.headers.get("authorization") or state["identity"] is None:
            return real(request)
        return state["identity"]

    app.state.authenticate = authenticate
    with TestClient(app, base_url=settings.public_url) as client:
        yield client, state


def create(client, **body):
    return client.post(
        "/api/v1/api-keys",
        json={"name": "ci", "role": "operator", "repositories": ["*"], **body},
    )


def bearer(token):
    return {"Authorization": "Bearer " + token}


def test_operator_key_triggers_syncs_and_is_recorded(
    session_app, settings, factory, catalog
):
    client, state = session_app
    _, _, identifier = observer(settings, factory, catalog)
    state["identity"] = person(settings, ["ops"])
    created = create(client)
    assert created.status_code == 201, created.text
    key = created.json()
    assert key["token"].startswith("rpka_" + key["id"] + ".")
    assert key["role"] == "operator" and key["repositories"] == ["*"]
    assert key["owner"] == "https://idp.example.com/|alice"
    assert key["expires_at"] is not None and key["last_used_at"] is None
    with factory() as db:
        row = db.get(ApiKey, key["id"])
        assert key["token"].split(".", 1)[1] not in row.verifier

    state["identity"] = None
    me = client.get("/api/v1/me", headers=bearer(key["token"])).json()
    assert me["auth_method"] == "apikey" and me["roles"] == ["operator"]
    assert me["name"] == "Alice (API key: ci)"
    # No cookie, Origin or CSRF token: bearer requests are not browser requests.
    response = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={**bearer(key["token"]), "Idempotency-Key": "nightly"},
    )
    assert response.status_code == 202, response.text
    with factory() as db:
        run = db.scalar(select(Run))
        assert run.actor == "apikey:" + key["id"]
        assert db.get(ApiKey, key["id"]).last_used_at is not None
        assert db.scalar(select(Audit).where(Audit.action == "trigger")).actor == (
            "apikey:" + key["id"]
        )


def test_key_never_expires_when_asked_and_expired_keys_stop_working(
    session_app, settings, factory, catalog
):
    client, state = session_app
    observer(settings, factory, catalog)
    state["identity"] = person(settings, ["ops"])
    forever = create(client, name="forever", expires_in_days=None).json()
    assert forever["expires_at"] is None
    soon = create(client, name="soon", expires_in_days=1).json()
    assert soon["expires_at"] is not None
    for days in (0, 366, -1):
        assert create(client, expires_in_days=days).status_code == 422
    with factory.begin() as db:
        db.execute(
            update(ApiKey)
            .where(ApiKey.id == soon["id"])
            .values(expires_at=now() - timedelta(seconds=1))
        )
        # A key created long ago without an expiry still works.
        db.execute(
            update(ApiKey)
            .where(ApiKey.id == forever["id"])
            .values(created_at=now() - timedelta(days=4000))
        )
    state["identity"] = None
    assert (
        client.get("/api/v1/repositories", headers=bearer(forever["token"])).status_code
        == 200
    )
    assert (
        client.get("/api/v1/repositories", headers=bearer(soon["token"])).status_code
        == 401
    )


def test_viewer_key_reads_but_cannot_trigger(session_app, settings, factory, catalog):
    client, state = session_app
    _, _, identifier = observer(settings, factory, catalog)
    state["identity"] = person(settings, ["ops"])
    key = create(client, role="viewer", repositories=[identifier]).json()
    state["identity"] = None
    headers = bearer(key["token"])
    assert (
        client.get("/api/v1/repositories", headers=headers).json()["items"][0]["id"]
        == identifier
    )
    response = client.post(
        f"/api/v1/repositories/{identifier}/sync",
        headers={**headers, "Idempotency-Key": "viewer"},
    )
    assert response.status_code == 403


def test_key_cannot_exceed_its_creator(session_app, settings, factory, catalog):
    client, state = session_app
    _, _, identifier = observer(settings, factory, catalog)
    # "readers" may view debian-13 only.
    state["identity"] = person(settings, ["readers"], "https://idp.example.com/|bob")
    assert create(client, role="operator", repositories=[identifier]).status_code == 403
    assert create(client, role="viewer", repositories=["*"]).status_code == 403
    assert create(client, role="viewer", repositories=[identifier]).status_code == 201
    assert create(client, role="administrator").status_code == 422
    assert create(client, role="publisher").status_code == 422
    assert create(client, repositories=["*", identifier]).status_code == 422
    assert create(client, repositories=["no-such-repository"]).status_code == 404


def test_keys_and_other_bearer_tokens_cannot_manage_keys(
    session_app, settings, factory, catalog
):
    client, state = session_app
    observer(settings, factory, catalog)
    state["identity"] = person(settings, ["admins"])
    key = create(client).json()
    state["identity"] = None
    headers = bearer(key["token"])
    assert client.get("/api/v1/api-keys", headers=headers).status_code == 403
    assert (
        client.post(
            "/api/v1/api-keys",
            headers=headers,
            json={"name": "x", "role": "viewer", "repositories": ["*"]},
        ).status_code
        == 403
    )
    assert (
        client.post(f"/api/v1/api-keys/{key['id']}/revoke", headers=headers).status_code
        == 403
    )
    # Even an administrator's key holds only the role it was given.
    assert client.get("/api/v1/me", headers=headers).json()["roles"] == ["operator"]
    # A non-interactive identity (an IdP machine token) cannot either.
    state["identity"] = Identity(
        "machine", "Machine", ["admins"], settings.role_bindings
    )
    assert client.get("/api/v1/api-keys").status_code == 403


def test_owners_see_and_revoke_their_own_keys_and_administrators_all(
    session_app, settings, factory, catalog
):
    client, state = session_app
    observer(settings, factory, catalog)
    alice = person(settings, ["ops"])
    carol = person(settings, ["ops"], "https://idp.example.com/|carol", "Carol")
    admin = person(settings, ["admins"], "https://idp.example.com/|root", "Root")
    state["identity"] = alice
    mine = create(client, name="alice-ci").json()
    state["identity"] = carol
    assert [
        item["name"] for item in client.get("/api/v1/api-keys").json()["items"]
    ] == []
    assert client.post(f"/api/v1/api-keys/{mine['id']}/revoke").status_code == 404
    create(client, name="carol-ci")
    state["identity"] = admin
    names = {item["name"] for item in client.get("/api/v1/api-keys").json()["items"]}
    assert names == {"alice-ci", "carol-ci"}
    assert all(
        "token" not in item and "verifier" not in item
        for item in client.get("/api/v1/api-keys").json()["items"]
    )
    assert client.post(f"/api/v1/api-keys/{mine['id']}/revoke").status_code == 204
    state["identity"] = None
    assert (
        client.get("/api/v1/repositories", headers=bearer(mine["token"])).status_code
        == 401
    )
    state["identity"] = alice
    item = client.get("/api/v1/api-keys").json()["items"][0]
    assert item["revoked_at"] is not None
    with factory() as db:
        actions = [row.action for row in db.scalars(select(Audit).order_by(Audit.id))]
        assert (
            actions.count("apikey.create") == 2 and actions.count("apikey.revoke") == 1
        )


def test_malformed_and_forged_tokens_are_refused(
    session_app, settings, factory, catalog
):
    client, state = session_app
    observer(settings, factory, catalog)
    state["identity"] = person(settings, ["ops"])
    key = create(client).json()
    state["identity"] = None
    identifier = key["id"]
    for token in (
        "rpka_",
        "rpka_" + identifier,
        "rpka_" + identifier + ".",
        "rpka_" + identifier + ".wrong-secret",
        "rpka_" + "0" * 36 + "." + key["token"].split(".", 1)[1],
        "rpka_" + identifier + "." + "x" * 200,
    ):
        response = client.get("/api/v1/repositories", headers=bearer(token))
        assert response.status_code == 401, token
        assert response.json()["detail"] == "Invalid API key"


def test_last_used_is_recorded_at_most_once_a_minute(
    session_app, settings, factory, catalog
):
    client, state = session_app
    observer(settings, factory, catalog)
    state["identity"] = person(settings, ["ops"])
    key = create(client).json()
    state["identity"] = None
    client.get("/api/v1/repositories", headers=bearer(key["token"]))
    with factory() as db:
        first = db.get(ApiKey, key["id"]).last_used_at
    client.get("/api/v1/repositories", headers=bearer(key["token"]))
    with factory() as db:
        assert db.get(ApiKey, key["id"]).last_used_at == first
    with factory.begin() as db:
        db.execute(
            update(ApiKey)
            .where(ApiKey.id == key["id"])
            .values(last_used_at=now() - LAST_USED_RESOLUTION - timedelta(seconds=1))
        )
    client.get("/api/v1/repositories", headers=bearer(key["token"]))
    with factory() as db:
        assert db.get(ApiKey, key["id"]).last_used_at > first


def test_local_administrator_creates_a_key_with_csrf_and_it_dies_with_local_login(
    settings, factory, catalog
):
    config = configuration(settings)
    observer(config, factory, catalog)
    app = create_app(config)
    with TestClient(app, base_url=config.public_url) as client:
        assert sign_in(client, config).status_code == 200
        me = client.get("/api/v1/me").json()
        browser = {"Origin": config.public_url, "X-CSRF-Token": me["csrf"]}
        client.post(
            "/auth/local/password",
            json={"current_password": BOOTSTRAP, "new_password": CHANGED},
            headers=browser,
        )
        me = client.get("/api/v1/me").json()
        browser = {"Origin": config.public_url, "X-CSRF-Token": me["csrf"]}
        body = {"name": "laptop", "role": "operator", "repositories": ["*"]}
        assert client.post("/api/v1/api-keys", json=body).status_code == 403
        created = client.post("/api/v1/api-keys", json=body, headers=browser)
        assert created.status_code == 201, created.text
        token = created.json()["token"]
        assert created.json()["owner"] == "local:administrator"
    with TestClient(app, base_url=config.public_url) as script:
        headers = bearer(token)
        assert script.get("/api/v1/repositories", headers=headers).status_code == 200
        config.local_admin_enabled = False
        assert script.get("/api/v1/repositories", headers=headers).status_code == 401
        config.local_admin_enabled = True
        assert script.get("/api/v1/repositories", headers=headers).status_code == 200
        # A password change keeps keys; recovery (a possible compromise) revokes them.
        reset_password(factory, "recovery-fixture-password-789")
        assert script.get("/api/v1/repositories", headers=headers).status_code == 401


def test_oidc_keys_stop_when_oidc_is_turned_off(
    session_app, settings, factory, catalog
):
    client, state = session_app
    observer(settings, factory, catalog)
    state["identity"] = person(settings, ["ops"])
    key = create(client).json()
    state["identity"] = None
    # Local login stays on so the application can start without OIDC.
    app = create_app(configuration(settings))
    with TestClient(app, base_url=settings.public_url) as other:
        assert (
            other.get("/api/v1/repositories", headers=bearer(key["token"])).status_code
            == 401
        )
