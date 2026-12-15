from copy import deepcopy
import json
from fastapi.testclient import TestClient

from repokiln_app.api import create_app
from repokiln_app.auth import Identity
from test_application import observer


def fields(payload, section):
    return {
        field["key"]: field["value"]
        for group in payload["sections"]
        if group["id"] == section
        for field in group["fields"]
    }


def test_settings_are_read_only_safe_and_repository_scoped(
    client, app, settings, factory, catalog, tmp_path, monkeypatch
):
    controller, kube, identifier = observer(settings, factory, catalog)
    other = deepcopy(catalog)
    other.update(id="docker", name="docker", cronJob="repokiln-docker")
    other["storage"]["subPath"] = "docker"
    kube.items.append(other)
    controller.reconcile()
    document = {
        "chartVersion": "0.9.0",
        "images": {"worker": "registry.example.com/worker:1"},
        "proxy": {
            "httpProxy": "http://alice:private-proxy-marker@squid.example.com:3128/private-path?token=private-query-marker",
            "httpsProxy": "http://squid.example.com:3128",
            "noProxy": "localhost,.svc",
        },
        "management": {
            "databaseSecret": "database-reference",
            "databaseURL": "postgresql://user:private-database-marker@server/db",
            "sessionSecret": "private-session-marker",
            "storage": {"enabled": True, "usageSeconds": 3600},
        },
        "password": "private-top-level-marker",
    }
    file = tmp_path / "deployment.json"
    file.write_text(json.dumps(document))
    monkeypatch.setattr(settings, "deployment_settings_path", str(file))
    payload = client.get("/api/v1/settings")
    assert payload.status_code == 200, payload.text
    values = payload.json()
    assert values["deployment_metadata_available"]
    assert fields(values, "proxy")["proxy.httpProxy"] == "http://squid.example.com:3128"
    assert (
        fields(values, "proxy")["proxy.httpsProxy"] == "http://squid.example.com:3128"
    )
    assert fields(values, "operations")["storage.usageSeconds"] == 3600
    for marker in (
        "private-proxy-marker",
        "private-query-marker",
        "private-database-marker",
        "private-session-marker",
        "private-top-level-marker",
        settings.oidc_client_secret,
        settings.session_secret,
    ):
        assert marker not in payload.text
    assert (
        len([section for section in values["sections"] if section["repository_id"]])
        == 2
    )
    app.state.authenticate = lambda request: Identity(
        "reader", "Reader", ["readers"], settings.role_bindings
    )
    payload = client.get("/api/v1/settings").json()
    assert [
        section["repository_id"]
        for section in payload["sections"]
        if section["repository_id"]
    ] == [identifier]
    assert client.post("/api/v1/settings", json={}).status_code == 405


def test_secret_proxy_values_are_never_loaded_or_returned(
    client, settings, tmp_path, monkeypatch
):
    file = tmp_path / "deployment.json"
    file.write_text(
        json.dumps(
            {
                "proxy": {
                    "existingSecret": "proxy-reference",
                    "httpsProxy": "http://hidden-host:3128",
                }
            }
        )
    )
    monkeypatch.setattr(settings, "deployment_settings_path", str(file))
    payload = client.get("/api/v1/settings")
    assert payload.status_code == 200
    assert "hidden-host" not in payload.text
    assert (
        fields(payload.json(), "proxy")["proxy.httpsProxy"]
        == "From Secret (value hidden)"
    )
    assert fields(payload.json(), "proxy")["proxy.existingSecret"] == "proxy-reference"


def test_settings_require_authentication_and_handle_missing_metadata(
    settings, client, tmp_path, monkeypatch
):
    with TestClient(create_app(settings), base_url=settings.public_url) as anonymous:
        assert anonymous.get("/api/v1/settings").status_code == 401
    assert (
        client.get("/api/v1/settings").json()["deployment_metadata_available"] is False
    )
    monkeypatch.setattr(
        settings, "deployment_settings_path", str(tmp_path / "missing.json")
    )
    assert client.get("/api/v1/settings").status_code == 503


def test_alpine_settings_are_visible_without_public_key_payloads(
    client, settings, factory, catalog
):
    catalog["type"] = "apk"
    catalog["apk"] = {
        "baseurl": "https://example.com/alpine",
        "branches": ["v3.23"],
        "repositories": ["main"],
        "architectures": ["x86_64"],
        "indexFormat": "v2",
        "signingKeys": {"test.pub": "public-key-payload-marker"},
    }
    _, _, identifier = observer(settings, factory, catalog)
    response = client.get("/api/v1/settings")
    assert response.status_code == 200
    section = next(
        x for x in response.json()["sections"] if x["repository_id"] == identifier
    )
    values = {field["key"]: field["value"] for field in section["fields"]}
    assert values["apk.baseurl"] == "https://example.com/alpine"
    assert values["apk.branches"] == "v3.23"
    assert values["apk.method"] == "https"
    assert "public-key-payload-marker" not in response.text


def test_pacman_settings_are_safe_and_visible(client, settings, factory, catalog):
    catalog["type"] = "pacman"
    catalog["url"] = "https://mirror.example.com/archlinux"
    catalog["ingress"] = {"enabled": True, "host": "mirror.example.com", "path": "/archlinux"}
    catalog["pacman"] = {
        "baseurl": "http://example.com/arch",
        "method": "http",
        "repositories": ["core", "extra"],
        "architectures": ["x86_64"],
        "includeFiles": True,
        "requireDatabaseSignature": False,
        "signingKeys": "public-key-payload-marker",
    }
    _, _, identifier = observer(settings, factory, catalog)
    response = client.get("/api/v1/settings")
    assert response.status_code == 200
    section = next(
        s for s in response.json()["sections"] if s["repository_id"] == identifier
    )
    values = {field["key"]: field["value"] for field in section["fields"]}
    assert values["pacman.repositories"] == "core, extra"
    assert values["pacman.includeFiles"] is True
    assert values["pacman.requireDatabaseSignature"] is False
    assert values["pacman.method"] == "http"
    assert values["ingress.path"] == "/archlinux"
    assert values["url"] == "https://mirror.example.com/archlinux"
    assert values["pacman.baseurl"] == "http://example.com/arch"
    assert "public-key-payload-marker" not in response.text
