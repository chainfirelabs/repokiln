from copy import deepcopy

from repokiln_app.auth import Identity
from test_application import observer


def test_category_filter_pagination_and_permissions(
    client, app, settings, factory, catalog
):
    catalog["category"] = "Stable"
    controller, kube, identifier = observer(settings, factory, catalog)
    for key, category in [("docker", "Stable"), ("edge", "Unstable"), ("legacy", None)]:
        other = deepcopy(catalog)
        other.update(id=key, name=key, cronJob="repokiln-" + key)
        other["storage"]["subPath"] = key
        if category is None:
            other.pop("category")
        else:
            other["category"] = category
        kube.items.append(other)
    controller.reconcile()
    response = client.get(
        "/api/v1/repositories", params={"category": "Stable", "limit": 1}
    )
    assert response.status_code == 200, response.text
    page = response.json()
    assert page["categories"] == ["", "Stable", "Unstable"]
    assert page["items"][0]["category"] == "Stable"
    assert page["items"][0]["config"]["category"] == "Stable"
    cursor = page["next_cursor"]
    assert cursor
    second = client.get(
        "/api/v1/repositories", params={"category": "Stable", "cursor": cursor}
    ).json()
    assert len(second["items"]) == 1
    assert second["items"][0]["id"] != page["items"][0]["id"]
    assert (
        client.get(
            "/api/v1/repositories", params={"category": "Unstable", "cursor": cursor}
        ).status_code
        == 422
    )
    uncategorized = client.get("/api/v1/repositories", params={"category": ""}).json()
    assert [r["name"] for r in uncategorized["items"]] == ["legacy"]
    assert uncategorized["items"][0]["category"] == ""
    app.state.authenticate = lambda request: Identity(
        "reader", "Reader", ["readers"], settings.role_bindings
    )
    scoped = client.get("/api/v1/repositories").json()
    assert scoped["categories"] == ["Stable"]
    assert [r["id"] for r in scoped["items"]] == [identifier]
    assert (
        client.get("/api/v1/repositories", params={"category": "Unstable"}).json()[
            "items"
        ]
        == []
    )


def test_category_reclassification_keeps_identity_and_archived_filter(
    client, settings, factory, catalog
):
    controller, kube, identifier = observer(settings, factory, catalog)
    original = client.get("/api/v1/repositories/" + identifier).json()
    assert original["category"] == ""
    kube.items[0]["category"] = "Internal / QA"
    controller.reconcile()
    updated = client.get("/api/v1/repositories/" + identifier).json()
    assert updated["id"] == original["id"]
    assert updated["config_hash"] == original["config_hash"]
    assert updated["category"] == "Internal / QA"
    assert "Internal / QA" in client.get("/api/v1/settings").text
    kube.items = []
    controller.reconcile()
    assert client.get("/api/v1/repositories").json()["categories"] == []
    archived = client.get(
        "/api/v1/repositories", params={"archived": "true", "category": "Internal / QA"}
    ).json()
    assert archived["categories"] == ["Internal / QA"]
    assert archived["items"][0]["id"] == identifier
