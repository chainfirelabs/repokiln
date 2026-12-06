from copy import deepcopy
from datetime import timedelta
import uuid

import pytest
from sqlalchemy import select, func
from repokiln_app.auth import Authentication, Identity
from repokiln_app.credential_bootstrap import reconcile
from repokiln_app.credentials import check
from repokiln_app.db import Credential, Audit, now
from test_application import observer


def specification(tmp_path):
    expiry = (now() + timedelta(days=180)).replace(microsecond=0).isoformat()
    entries = []
    for purpose in ("download", "publish"):
        identifier = str(uuid.uuid4())
        folder = tmp_path / identifier
        folder.mkdir()
        (folder / "secret").write_text(purpose[0] * 48)
        entries.append(
            {
                "id": identifier,
                "name": "helm-" + purpose,
                "purpose": purpose,
                "expiresAt": expiry,
            }
        )
    return [
        {
            "id": "debian-13",
            "mode": "hosted",
            "access": {"enabled": True, "mode": "managedTokens"},
            "publishing": {"enabled": True},
            "credentials": entries,
        }
    ]


def test_pre_discovery_bootstrap_is_idempotent_and_enables_api_without_ui(
    settings, factory, catalog, tmp_path
):
    spec = specification(tmp_path)
    assert reconcile(settings, factory, spec, tmp_path) == {
        "updated": 2,
        "revoked": 0,
        "declared": 2,
    }
    catalog.update(
        mode="hosted",
        access={"enabled": True, "mode": "managedTokens"},
        publishing={"enabled": True},
        bootstrap={"enabled": True},
    )
    _, _, repo_id = observer(settings, factory, catalog)
    with factory() as db:
        rows = db.scalars(select(Credential)).all()
        assert len(rows) == 2 and all(
            row.repositories == [repo_id] and row.managed_by == "helm" for row in rows
        )
        assert check(db, rows[0].id, "d" * 48, "download") is not None
        assert all(
            "d" * 48 not in row.verifier and "p" * 48 not in row.verifier
            for row in rows
        )
    assert reconcile(settings, factory, spec, tmp_path)["updated"] == 0
    publisher = spec[0]["credentials"][1]["id"]
    identity = Authentication(settings, factory).bearer(
        "rpk_" + publisher + "." + "p" * 48
    )
    assert identity.can_publish("debian-13") and not identity.can_manage_credentials(
        "debian-13"
    )
    assert not identity.can_publish("other")
    with factory() as db:
        assert (
            db.scalar(
                select(func.count())
                .select_from(Audit)
                .where(Audit.action == "credential.bootstrap")
            )
            == 2
        )


def test_helm_credential_controls_are_readonly_but_api_managed_repositories_remain_optional(
    client, app, settings, factory, catalog, tmp_path
):
    spec = specification(tmp_path)
    catalog.update(
        mode="hosted",
        access={"enabled": True, "mode": "managedTokens"},
        publishing={"enabled": True},
        bootstrap={"enabled": True},
    )
    controller, kube, repo_id = observer(settings, factory, catalog)
    reconcile(settings, factory, spec, tmp_path)
    app.state.authenticate = lambda request: Identity(
        "admin", "Admin", ["admins"], settings.role_bindings
    )
    listing = client.get("/api/v1/download-credentials").json()["items"]
    assert len(listing) == 2 and all(item["managed_by"] == "helm" for item in listing)
    assert "bootstrap_owner" not in str(listing) and "verifier" not in str(listing)
    body = {"name": "new", "purpose": "publish", "repositories": [repo_id]}
    assert client.post("/api/v1/download-credentials", json=body).status_code == 409
    assert (
        client.post(
            "/api/v1/download-credentials/" + listing[0]["id"] + "/revoke"
        ).status_code
        == 409
    )
    catalog["bootstrap"] = {"enabled": False}
    kube.items = [catalog]
    controller.reconcile()
    reconcile(settings, factory, [], tmp_path)
    assert client.post("/api/v1/download-credentials", json=body).status_code == 201
    assert (
        client.post(
            "/api/v1/download-credentials/" + listing[0]["id"] + "/revoke"
        ).status_code
        == 409
    )


def test_rotation_removal_and_ownership_validation_are_transactional(
    settings, factory, tmp_path
):
    spec = specification(tmp_path)
    reconcile(settings, factory, spec, tmp_path)
    download = spec[0]["credentials"][0]["id"]
    publish = spec[0]["credentials"][1]["id"]
    (tmp_path / download / "secret").write_text("r" * 48)
    assert reconcile(settings, factory, spec, tmp_path)["updated"] == 1
    with factory() as db:
        assert check(db, download, "d" * 48, "download") is None
        assert check(db, download, "r" * 48, "download")
    reduced = deepcopy(spec)
    reduced[0]["credentials"] = reduced[0]["credentials"][:1]
    assert reconcile(settings, factory, reduced, tmp_path)["revoked"] == 1
    with factory() as db:
        assert db.get(Credential, publish).revoked_at
    conflicting = deepcopy(reduced)
    conflicting[0]["id"] = "different-repo"
    with pytest.raises(ValueError, match="conflicts"):
        reconcile(settings, factory, conflicting, tmp_path)
    (tmp_path / download / "secret").write_text("invalid")
    with pytest.raises(ValueError, match="URL-safe"):
        reconcile(settings, factory, reduced, tmp_path)
    with factory() as db:
        assert not db.get(Credential, download).revoked_at
    assert reconcile(settings, factory, [], tmp_path)["revoked"] == 1


def test_bootstrap_cannot_adopt_manually_issued_credential_ids(
    settings, factory, tmp_path
):
    spec = specification(tmp_path)
    entry = spec[0]["credentials"][1]
    with factory.begin() as db:
        db.add(
            Credential(
                id=entry["id"],
                name="existing",
                purpose="download",
                verifier="a" * 64,
                repositories=[],
                actor="admin",
                expires_at=now() + timedelta(days=1),
            )
        )
    with pytest.raises(ValueError, match="conflicts"):
        reconcile(settings, factory, spec, tmp_path)
    with factory() as db:
        assert db.get(Credential, entry["id"]).managed_by == "api"
        assert db.scalar(select(func.count()).select_from(Credential)) == 1
