import base64
import hashlib

from fastapi.testclient import TestClient
from sqlalchemy import select

from repokiln_app.auth import Identity
from repokiln_app.credentials import create_authorizer
from repokiln_app.db import Artifact, Credential, Run
from test_application import observer


def admin(app, settings):
    app.state.authenticate = lambda request: Identity(
        "admin", "Admin", ["admins"], settings.role_bindings
    )


def test_read_credential_is_shown_once_scoped_and_revocable(
    client, app, settings, factory, catalog, tmp_path
):
    catalog["access"] = {"enabled": True, "mode": "managedTokens"}
    _, _, identifier = observer(settings, factory, catalog)
    admin(app, settings)
    created = client.post(
        "/api/v1/download-credentials",
        json={"name": "machine", "purpose": "download", "repositories": [identifier]},
    )
    assert created.status_code == 201, created.text
    token = created.json()
    assert token["secret"] and token["username"] == token["id"]
    listing = client.get("/api/v1/download-credentials").json()
    assert "secret" not in str(listing) and "verifier" not in str(listing)
    with factory() as db:
        assert (
            db.get(Credential, token["id"]).verifier
            == hashlib.sha256(token["secret"].encode()).hexdigest()
        )
    caller = "A" * 40
    folder = tmp_path / "debian-13"
    folder.mkdir()
    (folder / "token").write_text(caller)
    old = settings.download_callers
    settings.download_callers = str(tmp_path)
    auth = create_authorizer(settings)
    headers = {
        "X-repokiln-Caller": caller,
        "Authorization": "Basic "
        + base64.b64encode((token["id"] + ":" + token["secret"]).encode()).decode(),
    }
    with TestClient(auth) as private:
        assert private.get("/authorize/debian-13", headers=headers).status_code == 204
        assert (
            private.get(
                "/authorize/debian-13",
                headers={"Authorization": headers["Authorization"]},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/api/v1/download-credentials/" + token["id"] + "/revoke"
            ).status_code
            == 204
        )
        assert private.get("/authorize/debian-13", headers=headers).status_code == 401
    settings.download_callers = old


def test_operator_cannot_mint_credentials_and_public_repo_does_not_accept_managed(
    client, app, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    body = {"name": "bad", "purpose": "download", "repositories": [identifier]}
    assert client.post("/api/v1/download-credentials", json=body).status_code == 403
    admin(app, settings)
    assert client.post("/api/v1/download-credentials", json=body).status_code == 409


def test_ci_publish_credential_has_no_download_or_management_permission(
    client, app, settings, factory, catalog
):
    catalog.update(mode="hosted", publishing={"enabled": True})
    _, _, identifier = observer(settings, factory, catalog)
    admin(app, settings)
    token = client.post(
        "/api/v1/download-credentials",
        json={"name": "CI", "purpose": "publish", "repositories": [identifier]},
    ).json()
    from repokiln_app.auth import Authentication

    auth = Authentication(settings, factory)
    identity = auth.bearer(token["bearerToken"])
    assert identity.can_publish("debian-13")
    assert not identity.allows("debian-13", trigger=True)
    assert not identity.can_manage_credentials("debian-13")
    assert not identity.can_publish("another")


def test_publication_request_is_durable_and_never_queues_overlap(
    client, app, settings, factory, catalog
):
    catalog.update(mode="hosted", publishing={"enabled": True})
    controller, kube, identifier = observer(settings, factory, catalog)
    admin(app, settings)
    with factory.begin() as db:
        artifact = Artifact(
            repository_id=identifier,
            sha256="b" * 64,
            name="custom",
            version="1",
            architecture="amd64",
            size=50,
            actor="admin",
        )
        db.add(artifact)
    accepted = client.post(
        "/api/v1/repositories/" + identifier + "/publish",
        headers={"Idempotency-Key": "publication"},
    )
    assert accepted.status_code == 202, accepted.text
    assert (
        client.post(
            "/api/v1/repositories/" + identifier + "/publish",
            headers={"Idempotency-Key": "other"},
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/v1/repositories/" + identifier + "/publish",
            headers={"Idempotency-Key": "publication"},
        ).json()["id"]
        == accepted.json()["id"]
    )
    manifest = []
    kube.ensure_manifest = lambda name, payload, labels: manifest.append(payload)
    controller.dispatch()
    assert manifest[0]["artifacts"] == ["b" * 64]
    job = kube.created[0]
    assert job["metadata"]["labels"]["repokiln-kind"] == "publish"
    assert job["spec"]["template"]["spec"]["volumes"][-1]["name"] == "publication"
    job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
    kube.job_items = [job]
    controller.reconcile()
    with factory() as db:
        assert db.scalar(select(Artifact)).state == "published"
        run = db.get(Run, accepted.json()["id"])
        assert run.operation == "publish" and run.snapshot["mode"] == "hosted"
    assert (
        client.post(
            "/api/v1/repositories/" + identifier + "/sync",
            headers={"Idempotency-Key": "wrong-operation"},
        ).status_code
        == 409
    )


def test_readonly_validation_does_not_mark_mirror_fresh(
    client, settings, factory, catalog
):
    from repokiln_app.db import Repository

    catalog["validation"] = {"enabled": True, "cronJob": "validate-debian"}
    controller, kube, identifier = observer(settings, factory, catalog)
    original_cron = kube.cron
    kube.cron = lambda name: original_cron(catalog["cronJob"])
    accepted = client.post(
        "/api/v1/repositories/" + identifier + "/validate",
        headers={"Idempotency-Key": "validate-only"},
    )
    assert accepted.status_code == 202, accepted.text
    controller.dispatch()
    job = kube.created[0]
    assert job["metadata"]["labels"]["repokiln-kind"] == "validation"
    job["status"] = {"conditions": [{"type": "Complete", "status": "True"}]}
    kube.job_items = [job]
    controller.reconcile()
    with factory() as db:
        assert db.get(Run, accepted.json()["id"]).state == "succeeded"
        assert db.get(Repository, identifier).last_success is None
    detail = client.get("/api/v1/repositories/" + identifier).json()
    assert detail["validation"]["state"] == "succeeded"
    assert detail["latest_run"] is None


def test_promoted_publication_remains_visible_when_later_maintenance_fails(
    factory, settings, catalog
):
    from repokiln_app.controller import publication_promoted
    from repokiln_app.db import now

    _, _, identifier = observer(settings, factory, catalog)
    with factory.begin() as db:
        artifact = Artifact(
            repository_id=identifier,
            sha256="c" * 64,
            name="test",
            version="1",
            architecture="amd64",
            size=1,
            actor="admin",
        )
        db.add(artifact)
        db.flush()
        run = Run(
            repository_id=identifier,
            operation="publish",
            origin="manual",
            state="running",
            config_hash="a" * 64,
            payload={"artifact_ids": [artifact.id], "retire_ids": []},
        )
        db.add(run)
        db.flush()
        publication_promoted(db, run, now())
        run.state = "failed"
        identifier = run.id
    with factory() as db:
        run = db.get(Run, identifier)
        assert run.state == "failed" and run.payload["publicationPromoted"]
        assert db.scalar(select(Artifact)).state == "published"


def test_upload_streams_to_scoped_intake_and_rejects_identity_replacement(
    client, app, settings, factory, catalog, tmp_path, monkeypatch
):
    import httpx
    import repokiln_app.hosted as hosted

    catalog.update(
        mode="hosted", publishing={"enabled": True}, intakeURL="http://approved-intake"
    )
    _, _, identifier = observer(settings, factory, catalog)
    admin(app, settings)
    caller = tmp_path / "debian-13"
    caller.mkdir()
    (caller / "token").write_text("A" * 40)
    monkeypatch.setattr(settings, "intake_callers", str(tmp_path))
    original_client = httpx.AsyncClient
    received = []

    async def intake(request):
        assert str(request.url) == "http://approved-intake/uploads"
        assert request.headers["X-repokiln-Caller"] == "A" * 40
        content = await request.aread()
        received.append(content)
        return httpx.Response(
            201,
            json={
                "name": "fixture",
                "version": "1",
                "architecture": "amd64",
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            },
        )

    monkeypatch.setattr(
        hosted.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(intake), **kwargs
        ),
    )
    url = "/api/v1/repositories/" + identifier + "/uploads"
    response = client.post(url, content=b"package data")
    assert response.status_code == 201, response.text
    assert (
        client.post(url, content=b"package data").json()["id"] == response.json()["id"]
    )
    assert client.post(url, content=b"different bytes").status_code == 409
    assert received == [b"package data", b"package data", b"different bytes"]
    with factory() as db:
        assert len(db.scalars(select(Artifact)).all()) == 1
    app.state.authenticate = lambda request: Identity(
        "reader", "Reader", ["readers"], settings.role_bindings
    )
    assert client.post(url, content=b"forbidden").status_code == 403
    assert len(received) == 3
