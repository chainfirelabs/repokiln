import asyncio
import hashlib
import json
import uuid
import zlib
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from joserfc import jwk, jwt
from repokiln_app.api import create_app
from repokiln_app.auth import Authentication, Identity
from repokiln_app.capacity import Capacity
from repokiln_app.db import Attempt, LocalAdministrator, LogChunk, Repository, Run
from repokiln_app.login_limits import client_address
from repokiln_app.redaction import redact
from sqlalchemy import event
from test_application import observer
from test_local_auth import configuration, sign_in


def test_invalid_tokens_do_not_evict_keys_and_failed_fetches_are_bounded(settings):
    config = replace(settings, oidc_audience="machine-api")
    auth = Authentication(config, None)
    metadata, keys = Mock(), Mock()
    metadata.json.return_value = {
        "issuer": config.oidc_issuer,
        "jwks_uri": "https://idp.example.com/keys",
    }
    keys.json.return_value = {"keys": []}
    with patch("repokiln_app.auth.httpx.Client") as mocked:
        mocked.return_value.__enter__.return_value.get.side_effect = [metadata, keys]
        for _ in range(10):
            with pytest.raises(HTTPException):
                auth.bearer("eyJhbGciOiJSUzI1NiJ9.e30.invalid")
        assert mocked.return_value.__enter__.return_value.get.call_count == 2
    auth = Authentication(config, None)
    with patch("repokiln_app.auth.httpx.Client") as mocked:
        mocked.return_value.__enter__.return_value.get.side_effect = RuntimeError(
            "offline"
        )
        for _ in range(10):
            with pytest.raises(HTTPException):
                auth.bearer("eyJhbGciOiJSUzI1NiJ9.e30.invalid")
        assert mocked.return_value.__enter__.return_value.get.call_count == 1


def test_new_kid_can_rotate_after_minimum_refresh_interval(settings):
    config = replace(settings, oidc_audience="machine-api")
    auth = Authentication(config, None)
    key = jwk.RSAKey.generate_key(2048, parameters={"kid": "rotated"})
    auth.jwks = {"keys": []}
    auth.jwks_time = 100
    auth.jwks_attempt = 50
    metadata, keys = Mock(), Mock()
    metadata.json.return_value = {
        "issuer": config.oidc_issuer,
        "jwks_uri": "https://idp.example.com/keys",
    }
    keys.json.return_value = {"keys": [key.as_dict(private=False)]}
    import time

    token = jwt.encode(
        {"alg": "RS256", "kid": "rotated"},
        {
            "iss": config.oidc_issuer,
            "aud": config.oidc_audience,
            "sub": "test",
            "exp": int(time.time()) + 300,
            "groups": ["ops"],
        },
        key,
    )
    with (
        patch("repokiln_app.auth.time.monotonic", return_value=100),
        patch("repokiln_app.auth.httpx.Client") as mocked,
    ):
        mocked.return_value.__enter__.return_value.get.side_effect = [metadata, keys]
        assert auth.bearer(token).allows("debian-13")
        assert mocked.return_value.__enter__.return_value.get.call_count == 2


def test_scrypt_has_no_checked_out_connection_or_account_lock(settings, factory):
    config = configuration(settings)
    application = create_app(config)
    with TestClient(application, base_url=config.public_url) as client:

        def verify(password, encoded):
            assert application.state.sessions.kw["bind"].pool.checkedout() == 0
            with factory.begin() as db:
                account = db.get(LocalAdministrator, "administrator")
                account.password_hash = "password changed during verification"
            return True

        with patch("repokiln_app.local_auth.verify", side_effect=verify):
            assert sign_in(client, config).status_code == 401


def test_forwarded_clients_require_explicit_proxy_trust(settings):
    request = SimpleNamespace(
        client=SimpleNamespace(host="192.0.2.10"),
        headers={"x-forwarded-for": "198.51.100.1"},
    )
    assert client_address(request, settings) == "192.0.2.10"
    request.client.host = "10.0.0.2"
    request.headers["x-forwarded-for"] = "203.0.113.1, 198.51.100.2, 10.0.0.3"
    assert (
        client_address(request, replace(settings, trusted_proxy_cidrs=["10.0.0.0/8"]))
        == "198.51.100.2"
    )


def test_stream_fairness_releases_slots_after_errors():
    capacity = Capacity(total=3, per_caller=1)
    with capacity.slot("alice"):
        with pytest.raises(HTTPException) as error:
            with capacity.slot("alice"):
                pass
        assert error.value.status_code == 429
        with capacity.slot("bob"):
            pass
    with pytest.raises(RuntimeError):
        with capacity.slot("alice"):
            raise RuntimeError()
    assert capacity.callers == {}


def test_live_updates_pass_category_and_identity_correctly(
    client, app, settings, factory, catalog
):
    observer(settings, factory, catalog)
    endpoint = next(
        route.endpoint for route in app.routes if route.path == "/api/v1/updates/stream"
    )
    request = SimpleNamespace(is_disconnected=Mock())

    async def connected():
        return False

    request.is_disconnected = connected
    identity = Identity("operator", "Operator", ["ops"], settings.role_bindings)

    async def read_one():
        response = await endpoint(request, identity=identity, _slot=None)
        try:
            return await anext(response.body_iterator)
        finally:
            await response.body_iterator.aclose()

    payload = asyncio.run(read_one())
    assert (
        json.loads(payload.removeprefix("data: "))["items"][0]["name"]
        == catalog["name"]
    )


def test_dashboard_queries_do_not_grow_per_repository(
    client, app, settings, factory, catalog
):
    observer(settings, factory, catalog)
    engine = app.state.sessions.kw["bind"]
    counts = []

    def count(*args):
        counts.append(1)

    event.listen(engine, "before_cursor_execute", count)
    try:
        assert client.get("/api/v1/repositories?limit=200").status_code == 200
        first = len(counts)
        counts.clear()
        with factory.begin() as db:
            for i in range(20):
                db.add(
                    Repository(
                        id=str(uuid.uuid4()),
                        key="extra-" + str(i),
                        name="extra-" + str(i),
                        kind="apt",
                        config=catalog,
                        config_hash=catalog["configHash"],
                    )
                )
        assert len(client.get("/api/v1/repositories?limit=200").json()["items"]) == 21
        assert len(counts) == first and first <= 10
    finally:
        event.remove(engine, "before_cursor_execute", count)


def test_log_pages_have_a_byte_budget_without_skipping_chunks(
    client, settings, factory, catalog
):
    _, _, identifier = observer(settings, factory, catalog)
    run_id, attempt_id = str(uuid.uuid4()), str(uuid.uuid4())
    content = b"x" * 600000
    with factory.begin() as db:
        db.add(
            Run(
                id=run_id,
                repository_id=identifier,
                origin="external",
                state="succeeded",
                config_hash=catalog["configHash"],
            )
        )
        db.flush()
        db.add(
            Attempt(
                id=attempt_id,
                run_id=run_id,
                pod_uid=str(uuid.uuid4()),
                pod_name="fixture",
                state="Succeeded",
            )
        )
        db.flush()
        for _ in range(3):
            db.add(
                LogChunk(
                    attempt_id=attempt_id,
                    content="",
                    compressed=zlib.compress(content),
                    checksum=hashlib.sha256(content).hexdigest(),
                )
            )
    after = 0
    for _ in range(3):
        response = client.get(f"/api/v1/runs/{run_id}/logs?after={after}")
        assert response.status_code == 200
        items = response.json()["items"]
        assert len(items) == 1
        assert len(items[0]["content"]) == 600000
        after = items[-1]["id"]
    assert client.get(f"/api/v1/runs/{run_id}/logs?after={after}").json()["items"] == []


def test_metrics_require_authentication_and_hsts_is_present(settings):
    with TestClient(create_app(settings), base_url=settings.public_url) as client:
        response = client.get("/metrics")
        assert response.status_code == 401
        assert response.headers["strict-transport-security"] == "max-age=31536000"


def test_redaction_handles_json_and_caller_headers():
    assert json.loads(
        redact('{"token":"fake", "api_key": "fake", "secret": "fake"}')
    ) == {"token": "[REDACTED]", "api_key": "[REDACTED]", "secret": "[REDACTED]"}
    assert "fake" not in redact("X-repokiln-Caller: fake")
    assert "fake" not in redact(
        "DB_PASSWORD=fake OIDC_CLIENT_SECRET=fake REPLICATION_TOKEN=fake"
    )


def test_overlap_detection_keeps_ancestors_across_similar_sibling_names():
    from repokiln_app.controller import conflicting_roots

    def repo(identifier, subpath):
        return SimpleNamespace(
            id=identifier,
            archived=False,
            config={
                "storage": {
                    "type": "nfs",
                    "nfs": {"server": "nas", "path": "/export"},
                    "subPath": subpath,
                }
            },
        )

    # The repository-child sibling sorts before /repository/z as raw strings.
    a = repo("parent", "")
    b = repo("sibling", "repository-child")
    c = repo("nested", "repository/z")
    assert conflicting_roots([a, b, c]) == {"parent", "nested"}


def test_replication_database_work_does_not_block_event_loop(
    client, app, settings, monkeypatch
):
    import threading
    import time

    from repokiln_app import replication
    from starlette.datastructures import Headers
    from test_replication import admin, enroll, primary

    primary(settings, monkeypatch)
    admin(app, settings)
    peer, headers = enroll(client)
    actual = replication.peer_catalog
    threads = []

    def slow_catalog(db, row):
        threads.append(threading.get_ident())
        time.sleep(0.15)
        return actual(db, row)

    monkeypatch.setattr(replication, "peer_catalog", slow_catalog)
    endpoint = next(
        route.endpoint
        for route in app.routes
        if route.path == "/api/v1/replication/changes"
    )
    request = SimpleNamespace(headers=Headers(headers))

    async def disconnected():
        return False

    request.is_disconnected = disconnected

    async def scenario():
        ticks = 0
        stop = False

        async def heartbeat():
            nonlocal ticks
            while not stop:
                ticks += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(heartbeat())
        try:
            result = await endpoint(request, cursor="", wait=0, identifier=peer["id"])
            assert result["protocol"] == 1
        finally:
            stop = True
            await task
        return ticks

    main_thread = threading.get_ident()
    assert asyncio.run(scenario()) >= 3
    assert threads and all(thread != main_thread for thread in threads)


def test_busy_login_rejects_before_using_another_database_connection(settings):
    import threading
    from concurrent.futures import ThreadPoolExecutor
    entered,release=threading.Event(),threading.Event()
    config=configuration(settings);application=create_app(config)
    with TestClient(application,base_url=config.public_url) as client:
        queries=[]
        engine=application.state.sessions.kw['bind']
        def record(*args):queries.append(1)
        def blocked(password,encoded):
            entered.set();assert release.wait(5);return True
        event.listen(engine,'before_cursor_execute',record)
        try:
            with patch('repokiln_app.local_auth.verify',side_effect=blocked),ThreadPoolExecutor(max_workers=1) as pool:
                future=pool.submit(sign_in,client,config)
                assert entered.wait(5)
                before=len(queries)
                try:
                    assert sign_in(client,config).status_code==429
                    assert len(queries)==before
                finally:release.set()
                assert future.result(timeout=5).status_code==200
        finally:
            release.set();event.remove(engine,'before_cursor_execute',record)
