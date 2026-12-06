import uuid

import pytest

from sqlalchemy import select
from repokiln_app.auth import Identity
from repokiln_app.db import ReplicationPeer, ReplicationState, Repository, Run, now
from repokiln_app.replication_controller import schedule
from test_application import observer


def primary(settings, monkeypatch):
    monkeypatch.setattr(settings, "replication_role", "primary")


def admin(app, settings):
    app.state.authenticate = lambda request: Identity(
        "admin", "Admin", ["admins"], settings.role_bindings
    )


def enroll(client):
    response = client.post("/api/v1/replication/peers", json={"name": "Site A"})
    assert response.status_code == 201, response.text
    result = response.json()
    return result, {"Authorization": "Bearer " + result["authorization"]}


def test_private_assignments_scope_rotation_and_revocation(
    client, app, settings, factory, catalog, monkeypatch
):
    primary(settings, monkeypatch)
    catalog["access"] = {"enabled": True, "mode": "managedTokens"}
    catalog["replication"] = {
        "export": True,
        "cronJob": "replication",
        "gateway": "http://gateway",
    }
    _, _, repo = observer(settings, factory, catalog)
    admin(app, settings)
    peer, headers = enroll(client)
    contact = {"slots": [{"source": "debian-13", "kind": "apt", "protected": False}]}
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json=contact
        ).status_code
        == 200
    )
    body = {"revision": 1, "repositories": [repo]}
    assert (
        client.put("/api/v1/replication/peers/" + peer["id"], json=body).status_code
        == 422
    )
    contact["slots"][0]["protected"] = True
    client.post("/api/v1/replication/contact", headers=headers, json=contact)
    assert (
        client.put("/api/v1/replication/peers/" + peer["id"], json=body).status_code
        == 200
    )
    assert (
        client.put("/api/v1/replication/peers/" + peer["id"], json=body).status_code
        == 409
    )
    feed = client.get("/api/v1/replication/changes?wait=0", headers=headers).json()
    assert feed["items"][0]["private"] and feed["items"][0]["repository"] == repo
    other, otherheaders = enroll(client)
    assert (
        client.get("/api/v1/replication/changes?wait=0", headers=otherheaders).json()[
            "items"
        ]
        == []
    )
    gen = str(uuid.uuid4())
    assert (
        client.get(
            f"/api/v1/replication/content/{repo}/{gen}/manifest.json",
            headers=otherheaders,
        ).status_code
        == 404
    )
    # Unknown snapshot cannot be used as a path into the source tree.
    assert (
        client.get(
            f"/api/v1/replication/content/{repo}/{gen}/manifest.json", headers=headers
        ).status_code
        == 404
    )
    listing = client.get("/api/v1/replication").json()
    assert peer["token"] not in str(listing) and "verifier" not in str(listing)
    assert listing["peers"][0]["connected"]
    rotated = client.post("/api/v1/replication/peers/" + peer["id"] + "/rotate").json()
    assert (
        client.get("/api/v1/replication/changes?wait=0", headers=headers).status_code
        == 401
    )
    headers = {"Authorization": "Bearer rpl_" + peer["id"] + "." + rotated["token"]}
    assert (
        client.put(
            "/api/v1/replication/peers/" + peer["id"],
            json={"revision": 3, "repositories": [], "enabled": False},
        ).status_code
        == 200
    )
    assert (
        client.get("/api/v1/replication/changes?wait=0", headers=headers).status_code
        == 401
    )


def test_replica_management_requires_installation_admin_and_peer_auth_is_separate(
    client, app, settings, monkeypatch
):
    primary(settings, monkeypatch)
    assert client.get("/api/v1/replication").status_code == 403
    admin(app, settings)
    peer, headers = enroll(client)
    # Peer credentials cannot log into or administer the dashboard/API.
    from repokiln_app.auth import Authentication

    auth = Authentication(settings, app.state.sessions)
    import pytest
    from fastapi import HTTPException

    with pytest.raises(HTTPException):
        auth.bearer(peer["authorization"])
    assert client.get("/api/v1/replication/changes?wait=0").status_code == 401
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json={"protocol": 2}
        ).status_code
        == 409
    )
    assert (
        client.post(
            "/api/v1/replication/contact",
            headers=headers,
            json={"public_url": "javascript:alert(1)"},
        ).status_code
        == 422
    )


def test_snapshot_and_replica_scheduling_are_durable_and_do_not_overlap(
    settings, factory, catalog, monkeypatch
):
    primary(settings, monkeypatch)
    catalog["replication"] = {"export": True, "cronJob": "replication"}
    controller, kube, repo = observer(settings, factory, catalog)
    with factory.begin() as db:
        db.add(
            ReplicationPeer(
                id=str(uuid.uuid4()), name="site", verifier="x" * 64, assignments=[repo]
            )
        )
        db.add(
            Run(
                repository_id=repo,
                state="succeeded",
                operation="sync",
                origin="scheduled",
                config_hash=catalog["configHash"],
                finished_at=now(),
            )
        )
    schedule(controller)
    schedule(controller)
    with factory.begin() as db:
        runs = db.scalars(select(Run).where(Run.operation == "snapshot")).all()
        assert len(runs) == 1 and runs[0].state == "requested"
        runs[0].state = "succeeded"
        runs[0].finished_at = now()
    schedule(controller)
    with factory() as db:
        assert (
            len(db.scalars(select(Run).where(Run.operation == "snapshot")).all()) == 1
        )
    monkeypatch.setattr(settings, "replication_role", "replica")
    with factory.begin() as db:
        r = db.get(Repository, repo)
        r.config = {
            **r.config,
            "replication": {"source": "debian-13", "cronJob": "replication"},
        }
        db.add(
            ReplicationState(
                repository_id=repo,
                desired={
                    "generation": str(uuid.uuid4()),
                    "repository": str(uuid.uuid4()),
                    "private": True,
                },
            )
        )
    schedule(controller)
    with factory() as db:
        assert not db.scalar(select(Run).where(Run.operation == "replicate"))
    with factory.begin() as db:
        r = db.get(Repository, repo)
        r.config = {**r.config, "access": {"enabled": True}}
    schedule(controller)
    schedule(controller)
    with factory.begin() as db:
        run = db.scalar(select(Run).where(Run.operation == "replicate"))
        assert run and run.state == "requested"
        run.state = "succeeded"
        run.finished_at = now()
    schedule(controller)
    with factory() as db:
        assert db.get(ReplicationState, repo).applied is not None


def test_private_content_gateway_is_authenticated_scoped_and_revocable(
    client, app, settings, factory, catalog, monkeypatch, tmp_path
):
    import httpx

    primary(settings, monkeypatch)
    admin(app, settings)
    catalog["access"] = {"enabled": True}
    catalog["replication"] = {
        "export": True,
        "cronJob": "replication",
        "gateway": "http://gateway:8085",
    }
    _, _, repo = observer(settings, factory, catalog)
    peer, headers = enroll(client)
    client.post(
        "/api/v1/replication/contact",
        headers=headers,
        json={"slots": [{"source": "debian-13", "kind": "apt", "protected": True}]},
    )
    assert (
        client.put(
            "/api/v1/replication/peers/" + peer["id"],
            json={"revision": 1, "repositories": [repo]},
        ).status_code
        == 200
    )
    generation = str(uuid.uuid4())
    with factory.begin() as db:
        db.add(
            Run(
                id=generation,
                repository_id=repo,
                state="succeeded",
                operation="snapshot",
                origin="replication",
                config_hash=catalog["configHash"],
            )
        )
    caller = tmp_path / "debian-13"
    caller.mkdir()
    (caller / "token").write_text("local-only-gateway-token-" + "x" * 40)
    monkeypatch.setattr(settings, "replication_callers", str(tmp_path))
    requests = []

    def handle(request):
        requests.append(request)
        assert (
            request.headers["Authorization"]
            == "Bearer local-only-gateway-token-" + "x" * 40
        )
        assert peer["token"] not in str(request.headers)
        return httpx.Response(200, content=b"private-package-bytes")

    realclient = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: realclient(transport=httpx.MockTransport(handle)),
    )
    url = f"/api/v1/replication/content/{repo}/{generation}/files/pool/a.deb"
    assert client.get(url).status_code == 401
    assert client.get(url, headers=headers).content == b"private-package-bytes"
    assert len(requests) == 1
    assert (
        client.put(
            "/api/v1/replication/peers/" + peer["id"],
            json={"revision": 2, "repositories": []},
        ).status_code
        == 200
    )
    assert client.get(url, headers=headers).status_code == 404
    assert len(requests) == 1


def test_snapshot_dispatch_uses_approved_template_and_keeps_logs_as_a_separate_run(
    settings, factory, catalog, monkeypatch
):
    from copy import deepcopy

    primary(settings, monkeypatch)
    catalog["replication"] = {"export": True, "cronJob": "snapshot-template"}
    controller, kube, repo = observer(settings, factory, catalog)
    original = kube.cron

    def cron(name):
        assert name == "snapshot-template"
        value = deepcopy(original(catalog["cronJob"]))
        value["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0][
            "args"
        ] = ["snapshot"]
        return value

    kube.cron = cron
    with factory.begin() as db:
        db.add(ReplicationPeer(name="site", verifier="x" * 64, assignments=[repo]))
        db.add(
            Run(
                repository_id=repo,
                state="succeeded",
                operation="sync",
                origin="scheduled",
                config_hash=catalog["configHash"],
                finished_at=now(),
            )
        )
    schedule(controller)
    controller.dispatch()
    assert len(kube.created) == 1
    job = kube.created[0]
    assert job["metadata"]["labels"]["repokiln-kind"] == "snapshot"
    args = job["spec"]["template"]["spec"]["containers"][0]["args"]
    assert args == [
        "snapshot",
        "--generation",
        job["metadata"]["labels"]["repokiln-run-id"],
    ]
    assert job["spec"]["podFailurePolicy"]["rules"][0]["onExitCodes"]["values"] == [75]


def test_gateway_rejects_wrong_tokens_and_symlink_escapes(tmp_path):
    from fastapi.testclient import TestClient
    from repokiln_app.replication_gateway import create_app

    token = tmp_path / "token"
    token.write_text("gateway-test-" + "x" * 40)
    snapshots = tmp_path / "snapshots"
    snapshots.mkdir()
    generation = str(uuid.uuid4())
    folder = snapshots / generation
    folder.mkdir()
    (folder / "manifest.json").write_text("{}")
    (folder / "files").mkdir()
    (folder / "files" / "escape").symlink_to(token)
    with TestClient(create_app(snapshots, token)) as gateway:
        assert gateway.get("/" + generation + "/manifest.json").status_code == 401
        headers = {"Authorization": "Bearer " + token.read_text()}
        assert (
            gateway.get("/" + generation + "/manifest.json", headers=headers).json()
            == {}
        )
        assert (
            gateway.get("/" + generation + "/files/escape", headers=headers).status_code
            == 404
        )
        assert (
            gateway.get("/" + generation + "/../token", headers=headers).status_code
            == 404
        )


def test_replica_long_poll_persists_assignment_and_retains_applied_on_unassignment(
    settings, factory, catalog, monkeypatch
):
    import httpx, threading
    from repokiln_app.replication_controller import connect

    catalog["replication"] = {"source": "debian-13", "cronJob": "replication"}
    catalog["access"] = {"enabled": True}
    _, _, repo = observer(settings, factory, catalog)
    monkeypatch.setattr(settings, "replication_primary", "https://primary.example.com")
    monkeypatch.setattr(settings, "replication_peer", str(uuid.uuid4()))
    monkeypatch.setattr(settings, "replication_token", "fixture-peer-token-" + "x" * 40)
    generation = str(uuid.uuid4())
    stop = threading.Event()
    contacts = []

    def handle(request):
        if request.url.path.endswith("/contact"):
            import json

            contacts.append(json.loads(request.content))
            return httpx.Response(
                200,
                json={
                    "protocol": 1,
                    "cursor": "revision1",
                    "items": [
                        {
                            "source": "debian-13",
                            "repository": str(uuid.uuid4()),
                            "kind": "apt",
                            "private": True,
                            "generation": generation,
                        }
                    ],
                },
            )
        stop.set()
        return httpx.Response(200, json={"protocol": 1, "items": []})

    original = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handle))
    )
    connect(settings, factory, stop)
    assert contacts[0]["slots"][0]["protected"] is True
    with factory.begin() as db:
        state = db.get(ReplicationState, repo)
        assert state.desired["generation"] == generation
        state.applied = generation
    stop.clear()

    def removed(request):
        if request.url.path.endswith("/contact"):
            return httpx.Response(
                200, json={"protocol": 1, "cursor": "revision2", "items": []}
            )
        stop.set()
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(removed))
    )
    connect(settings, factory, stop)
    with factory() as db:
        state = db.get(ReplicationState, repo)
        assert state.desired == {} and state.applied == generation


def test_private_replica_real_https_transfer_and_offline_serving(
    client, app, settings, factory, catalog, monkeypatch, tmp_path
):
    import importlib.util, httpx, shutil, ssl, subprocess, threading
    from pathlib import Path
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    import pytest

    if not shutil.which("openssl") or not shutil.which("gpg"):
        pytest.skip("OpenSSL and GnuPG required")
    fixture_path = (
        Path(__file__).resolve().parents[2] / "tests/test_replication_transfer.py"
    )
    spec = importlib.util.spec_from_file_location("replication_fixture", fixture_path)
    fixture = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fixture)
    tree = fixture.TransferTests()
    tree.setUp()
    server = None
    try:
        primary(settings, monkeypatch)
        admin(app, settings)
        catalog["access"] = {"enabled": True}
        catalog["replication"] = {
            "export": True,
            "cronJob": "replication",
            "gateway": "http://local-gateway:8085",
        }
        _, _, repo = observer(settings, factory, catalog)
        peer, headers = enroll(client)
        client.post(
            "/api/v1/replication/contact",
            headers=headers,
            json={"slots": [{"source": "debian-13", "kind": "apt", "protected": True}]},
        )
        assert (
            client.put(
                "/api/v1/replication/peers/" + peer["id"],
                json={"revision": 1, "repositories": [repo]},
            ).status_code
            == 200
        )
        generation = str(uuid.uuid4())
        fixture.transfer.snapshot(tree.source, generation, tree.config)
        snapshot = tree.source / ".replication" / generation
        with factory.begin() as db:
            db.add(
                Run(
                    id=generation,
                    repository_id=repo,
                    state="succeeded",
                    operation="snapshot",
                    origin="replication",
                    config_hash=catalog["configHash"],
                )
            )
        callers = tmp_path / "callers" / "debian-13"
        callers.mkdir(parents=True)
        (callers / "token").write_text("gateway-fixture-" + "x" * 40)
        monkeypatch.setattr(settings, "replication_callers", str(callers.parent))
        original = httpx.Client

        def gateway(request):
            assert (
                request.headers["Authorization"]
                == "Bearer " + (callers / "token").read_text()
            )
            assert peer["token"] not in str(request.headers)
            path = "/".join(request.url.path.split("/")[2:])
            return httpx.Response(200, content=(snapshot / path).read_bytes())

        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kw: original(transport=httpx.MockTransport(gateway)),
        )
        cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-keyout",
                str(key),
                "-out",
                str(cert),
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=DNS:localhost",
            ],
            check=True,
            capture_output=True,
        )

        class Bridge(BaseHTTPRequestHandler):
            def do_GET(self):
                response = client.get(self.path, headers=dict(self.headers))
                self.send_response(response.status_code)
                self.send_header("Content-Length", str(len(response.content)))
                self.end_headers()
                self.wfile.write(response.content)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Bridge)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        server.socket = context.wrap_socket(server.socket, server_side=True)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setenv(
            "REPLICATION_PRIMARY_URL", f"https://localhost:{server.server_address[1]}"
        )
        monkeypatch.setenv("REPLICATION_PEER_ID", peer["id"])
        monkeypatch.setenv("REPLICATION_TOKEN", peer["token"])
        monkeypatch.setenv("REPLICATION_CA", str(cert))
        transport = fixture.transfer.Client()
        fixture.transfer.receive(tree.dest, generation, repo, tree.config, transport)
        # Replica retains usable bytes independently of the primary connection.
        server.shutdown()
        server.server_close()
        server = None
        assert (
            tree.dest / "repository/pool/main/example.deb"
        ).read_bytes() == b"package-one"
        assert (tree.dest / "repository/dists/trixie/Release.gpg").is_file()
    finally:
        if server:
            server.shutdown()
            server.server_close()
        tree.tearDown()


def test_snapshot_concurrency_cap_applies_across_different_repositories(
    settings, factory, catalog, monkeypatch
):
    from copy import deepcopy

    primary(settings, monkeypatch)
    monkeypatch.setattr(settings, "replication_concurrency", 1)
    catalog["replication"] = {"export": True, "cronJob": "snapshot"}
    controller, kube, _ = observer(settings, factory, catalog)
    second = deepcopy(catalog)
    second["id"] = "other"
    second["name"] = "other"
    second["storage"]["subPath"] = "other"
    kube.items.append(second)
    controller.reconcile()
    with factory.begin() as db:
        repos = db.scalars(select(Repository)).all()
        db.add(
            ReplicationPeer(
                name="site", verifier="x" * 64, assignments=[r.id for r in repos]
            )
        )
        for r in repos:
            db.add(
                Run(
                    repository_id=r.id,
                    state="succeeded",
                    operation="sync",
                    origin="scheduled",
                    config_hash=r.config_hash,
                    finished_at=now(),
                )
            )
    schedule(controller)
    schedule(controller)
    with factory() as db:
        assert (
            len(db.scalars(select(Run).where(Run.operation == "snapshot")).all()) == 1
        )


def test_private_alpine_assignment_and_replica_contact(
    client, app, settings, factory, catalog, monkeypatch
):
    primary(settings, monkeypatch)
    catalog.update(
        type="apk",
        apk={
            "branches": ["v3.23"],
            "repositories": ["main"],
            "architectures": ["x86_64"],
        },
    )
    catalog["access"] = {"enabled": True, "mode": "basic"}
    catalog["replication"] = {
        "export": True,
        "cronJob": "replication",
        "gateway": "http://gateway",
    }
    _, _, repo = observer(settings, factory, catalog)
    admin(app, settings)
    peer, headers = enroll(client)
    contact = {"slots": [{"source": "debian-13", "kind": "apk", "protected": False}]}
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json=contact
        ).status_code
        == 200
    )
    url = "/api/v1/replication/peers/" + peer["id"]
    assert (
        client.put(url, json={"revision": 1, "repositories": [repo]}).status_code == 422
    )
    contact["slots"][0]["protected"] = True
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json=contact
        ).status_code
        == 200
    )
    assert (
        client.put(url, json={"revision": 1, "repositories": [repo]}).status_code == 200
    )
    item = client.get("/api/v1/replication/changes?wait=0", headers=headers).json()[
        "items"
    ][0]
    assert item["kind"] == "apk" and item["private"]
    # APK mirroring does not accidentally enable the RPM/DEB publishing handlers.
    assert (
        client.post(
            f"/api/v1/repositories/{repo}/publish",
            headers={"Idempotency-Key": "apk-publish-rejected"},
        ).status_code
        == 409
    )


def test_private_pacman_assignment_and_replica_contact(
    client, app, settings, factory, catalog, monkeypatch
):
    primary(settings, monkeypatch)
    catalog.update(
        type="pacman",
        pacman={
            "repositories": ["core"],
            "architectures": ["x86_64"],
        },
    )
    catalog["access"] = {"enabled": True, "mode": "basic"}
    catalog["replication"] = {
        "export": True,
        "cronJob": "replication",
        "gateway": "http://gateway",
    }
    _, _, repo = observer(settings, factory, catalog)
    admin(app, settings)
    peer, headers = enroll(client)
    contact = {"slots": [{"source": "debian-13", "kind": "pacman", "protected": False}]}
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json=contact
        ).status_code
        == 200
    )
    url = "/api/v1/replication/peers/" + peer["id"]
    assert (
        client.put(url, json={"revision": 1, "repositories": [repo]}).status_code == 422
    )
    contact["slots"][0]["protected"] = True
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json=contact
        ).status_code
        == 200
    )
    assert (
        client.put(url, json={"revision": 1, "repositories": [repo]}).status_code == 200
    )
    item = client.get("/api/v1/replication/changes?wait=0", headers=headers).json()[
        "items"
    ][0]
    assert item["kind"] == "pacman" and item["private"]
    # Pacman mirroring does not accidentally enable the RPM/DEB publishing handlers.
    assert (
        client.post(
            f"/api/v1/repositories/{repo}/publish",
            headers={"Idempotency-Key": "pacman-publish-rejected"},
        ).status_code
        == 409
    )


@pytest.mark.parametrize("private", [False, True])
def test_worker_checks_and_revocation_during_controller_long_poll(
    client, app, settings, factory, catalog, monkeypatch, private
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from repokiln_app import replication

    primary(settings, monkeypatch)
    catalog["access"] = {"enabled": private, "mode": "managedTokens"}
    catalog["replication"] = {
        "export": True,
        "cronJob": "replication",
        "gateway": "http://gateway",
    }
    _, _, repo = observer(settings, factory, catalog)
    admin(app, settings)
    peer, headers = enroll(client)
    contact = {"slots": [{"source": "debian-13", "kind": "apt", "protected": private}]}
    assert (
        client.post(
            "/api/v1/replication/contact", headers=headers, json=contact
        ).status_code
        == 200
    )
    assigned = client.put(
        "/api/v1/replication/peers/" + peer["id"],
        json={"revision": 1, "repositories": [repo]},
    )
    assert assigned.status_code == 200
    feed = client.get("/api/v1/replication/changes?wait=0", headers=headers).json()
    entered = threading.Event()
    actual = replication.peer_catalog

    def observed_catalog(db, row):
        entered.set()
        return actual(db, row)

    monkeypatch.setattr(replication, "peer_catalog", observed_catalog)
    with ThreadPoolExecutor(max_workers=1) as pool:
        poll = pool.submit(
            client.get,
            "/api/v1/replication/changes",
            params={"cursor": feed["cursor"], "wait": 25},
            headers=headers,
        )
        try:
            assert entered.wait(5), "Controller never entered its long poll"
            # Actual worker authorization/activation checks must coexist with it.
            for _ in range(3):
                response = client.get(
                    "/api/v1/replication/changes?wait=0", headers=headers
                )
                assert response.status_code == 200, response.text
                assert response.json()["items"][0]["repository"] == repo
            assert not poll.done(), "The test must keep the controller poll open"
            # Only a second waiting controller poll is subject to the peer limit.
            duplicate = client.get(
                "/api/v1/replication/changes",
                params={"cursor": feed["cursor"], "wait": 1},
                headers=headers,
            )
            assert duplicate.status_code == 429
            initial = client.get("/api/v1/replication/changes", headers=headers)
            assert initial.status_code == 200
        finally:
            # Wake the real long poll and prove current grants still govern checks.
            revoked = client.put(
                "/api/v1/replication/peers/" + peer["id"],
                json={"revision": assigned.json()["revision"], "repositories": []},
            )
            assert revoked.status_code == 200
            assert (
                client.get(
                    "/api/v1/replication/changes?wait=0", headers=headers
                ).json()["items"]
                == []
            )
            response = poll.result(timeout=5)
            assert response.status_code == 200
            assert response.json()["items"] == []
    # A finished controller request must release the waiting-poll slot.
    assert (
        client.get(
            "/api/v1/replication/changes",
            params={"cursor": response.json()["cursor"], "wait": 1},
            headers=headers,
        ).status_code
        == 200
    )
