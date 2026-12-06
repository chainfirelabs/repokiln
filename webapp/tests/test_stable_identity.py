"""Renaming Kubernetes resources must not discard identities from a restored DB."""

import uuid
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient
from repokiln_app.api import create_app
from repokiln_app.credential_bootstrap import reconcile
from repokiln_app.db import Credential, Installation, Repository
from repokiln_app.identifiers import installation_id, repository_id
from sqlalchemy import select
from test_application import observer
from test_credential_bootstrap import specification


def test_preserve_repository_and_bootstrap_owner_after_resource_rename(
    settings, factory, catalog, tmp_path
):
    old = replace(settings, namespace="legacy", release="legacy-primary")
    old_owner = installation_id(old)
    old_repo = repository_id(old, catalog["id"])
    spec = specification(tmp_path)
    reconcile(old, factory, spec, tmp_path)
    observer(old, factory, catalog)
    renamed = replace(
        old,
        namespace="repokiln",
        release="repokiln",
        stable_installation_id=old_owner,
        stable_repository_ids={catalog["id"]: old_repo},
    )
    renamed_catalog = {**catalog, "cronJob": "repokiln-debian-13"}
    observer(renamed, factory, renamed_catalog)
    assert reconcile(renamed, factory, spec, tmp_path)["updated"] == 0
    assert installation_id(renamed) == old_owner
    assert repository_id(renamed, catalog["id"]) == old_repo
    with factory() as db:
        repositories = db.scalars(select(Repository)).all()
        assert len(repositories) == 1
        assert repositories[0].id == old_repo and not repositories[0].archived
        assert repositories[0].config["cronJob"] == "repokiln-debian-13"
        assert all(
            c.bootstrap_owner == old_owner and c.repositories == [old_repo]
            for c in db.scalars(select(Credential)).all()
        )


def test_api_uses_pinned_installation_identity(settings, factory):
    identifier = str(uuid.uuid4())
    renamed = replace(
        settings,
        namespace="repokiln",
        release="repokiln",
        stable_installation_id=identifier,
    )
    with TestClient(create_app(renamed), base_url=renamed.public_url) as client:
        assert client.get("/readyz").status_code == 200
    with factory() as db:
        rows = db.scalars(select(Installation)).all()
        assert len(rows) == 1
        assert rows[0].id == identifier
        assert rows[0].config["namespace"] == "repokiln"
        assert rows[0].config["release"] == "repokiln"


def test_pinned_identities_validate_and_defaults_stay_compatible(settings):
    expected = str(
        uuid.uuid5(
            uuid.NAMESPACE_URL,
            "/".join(
                (settings.cluster, settings.namespace, settings.release, "new-repo")
            ),
        )
    )
    assert repository_id(settings, "new-repo") == expected
    with pytest.raises(ValueError, match="canonical UUID"):
        replace(settings, stable_installation_id="not-a-uuid").validate()
    identifier = str(uuid.uuid4())
    with pytest.raises(ValueError, match="unique"):
        replace(
            settings, stable_repository_ids={"a": identifier, "b": identifier}
        ).validate()
