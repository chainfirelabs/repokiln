"""Real TLS NGINX Basic/managed authentication. Requires local Docker images."""

from pathlib import Path
import base64
import os
import secrets
import shutil
import ssl
import subprocess
import tempfile
import time
import uuid
from urllib.request import Request, urlopen
from urllib.error import HTTPError
import yaml
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from repokiln_app.db import Credential, Repository, database, now
from datetime import timedelta

ROOT = Path(__file__).resolve().parents[2]
WORKER = os.environ.get("WORKER_IMAGE", "repokiln-worker:v2-dev")
APP = os.environ.get("WEBAPP_IMAGE", "repokiln-webapp:v2-dev")
NGINX = "nginx/nginx-unprivileged:1.30.8-alpine"
network = "repokiln-private-" + secrets.token_hex(4)
containers = []


def run(args, **kwargs):
    result = subprocess.run(
        list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
    )
    if result.returncode:
        raise RuntimeError(
            "Smoke command failed: " + result.stderr.decode(errors="replace")
        )
    return result.stdout.decode().strip()


def container(args):
    name = "repokiln-smoke-" + secrets.token_hex(4)
    containers.append(name)
    run(["docker", "run", "-d", "--rm", "--name", name, *args])
    return name


def render(root, mode, enabled=True):
    values = yaml.safe_load((ROOT / "webapp/examples/values.yaml").read_text())
    values["repositories"] = yaml.safe_load(
        (ROOT / "charts/repokiln/values.yaml").read_text()
    )["repositories"]
    repo = values["repositories"][0]
    repo["access"] = {
        "enabled": enabled,
        "mode": mode,
        "existingSecret": "readers",
        "authorizationSecret": "caller",
        "externalTLS": True,
    }
    (root / "values.yaml").write_text(yaml.safe_dump(values))
    docs = list(
        yaml.safe_load_all(
            run(
                [
                    "helm",
                    "template",
                    "test",
                    ROOT / "charts/repokiln",
                    "-f",
                    root / "values.yaml",
                ]
            )
        )
    )
    config = next(
        item
        for item in docs
        if item
        and item["kind"] == "ConfigMap"
        and item["metadata"]["name"] == "test-debian-13"
    )
    pod = next(
        item
        for item in docs
        if item
        and item["kind"] == "Deployment"
        and item["metadata"]["name"] == "test-debian-13-web"
    )["spec"]["template"]["spec"]
    if enabled:
        init = next(
            item for item in pod["initContainers"] if item["name"] == "init-access"
        )
        run(
            [
                "docker",
                "run",
                "--rm",
                "--user",
                "1000:1000",
                "--read-only",
                "-v",
                str(root / "credentials") + ":/credentials:ro",
                "-v",
                str(root / "runtime") + ":/auth-runtime",
                "--entrypoint",
                "python3",
                WORKER,
                "-c",
                *init["args"],
            ]
        )
    nginx = config["data"]["nginx.conf"].replace(
        "listen 8080;",
        "listen 8080 ssl;\nssl_certificate /edge/cert.pem;\nssl_certificate_key /edge/key.pem;",
    )
    (root / "nginx.conf").write_text(nginx)


def start_nginx(root):
    name = container(
        [
            "--network",
            network,
            "--network-alias",
            "repository",
            "--user",
            "1000:1000",
            "--read-only",
            "--tmpfs",
            "/tmp:uid=1000,gid=1000",
            "-p",
            "127.0.0.1::8080",
            "-v",
            str(root / "mirror") + ":/mirror:ro",
            "-v",
            str(root / "runtime") + ":/auth-runtime:ro",
            "-v",
            str(root / "edge") + ":/edge:ro",
            "-v",
            str(root / "nginx.conf") + ":/config/nginx.conf:ro",
            "--entrypoint",
            "nginx",
            NGINX,
            "-c",
            "/config/nginx.conf",
            "-g",
            "daemon off;",
        ]
    )
    port = run(["docker", "port", name, "8080/tcp"]).split(":")[-1]
    context = ssl.create_default_context(cafile=str(root / "edge/cert.pem"))

    def get(path, authorization=None, method="GET", headers=None):
        request = Request(
            "https://127.0.0.1:" + port + path, method=method, headers=headers or {}
        )
        if authorization:
            request.add_header("Authorization", authorization)
        try:
            with urlopen(request, context=context, timeout=5) as response:
                return response.status, response.read()
        except HTTPError as error:
            return error.code, error.read()

    for _ in range(30):
        try:
            if get("/healthz")[0] == 200:
                return name, get
        except Exception:
            time.sleep(0.2)
    raise RuntimeError("NGINX failed to start")


def basic(username, password):
    return "Basic " + base64.b64encode((username + ":" + password).encode()).decode()


try:
    run(["docker", "network", "create", network])
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        root.chmod(0o755)
        for name in ("mirror", "credentials", "runtime", "edge"):
            (root / name).mkdir(parents=True)
        if os.environ.get("PUBLISHER_FIXTURE"):
            shutil.copytree(
                Path(os.environ["PUBLISHER_FIXTURE"]),
                root / "mirror",
                dirs_exist_ok=True,
                symlinks=True,
            )
        else:
            (root / "mirror/repository").mkdir()
        (root / "mirror/repository/package.deb").write_bytes(b"fixture package data")
        (root / "mirror/repository/escape").symlink_to("/etc", target_is_directory=True)
        run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1,DNS:localhost,DNS:repository",
                "-keyout",
                root / "edge/key.pem",
                "-out",
                root / "edge/cert.pem",
            ]
        )
        password = secrets.token_urlsafe(32)
        hashed = run(
            ["openssl", "passwd", "-6", "-stdin"], input=(password + "\n").encode()
        )
        (root / "credentials/htpasswd").write_text("machine:" + hashed + "\n")
        render(root, "basic")
        name, get = start_nginx(root)
        assert get("/package.deb")[0] == 401
        assert get("/package.deb", basic("machine", "wrong"))[0] == 401
        assert get("/package.deb", basic("machine", password))[0] == 200
        assert get("/package.deb", basic("machine", password), method="HEAD")[0] == 200
        assert get(
            "/package.deb", basic("machine", password), headers={"Range": "bytes=0-4"}
        ) == (206, b"fixtu")
        assert get("/escape/passwd", basic("machine", password))[0] in (403, 404)
        if os.environ.get("PUBLISHER_FIXTURE"):
            client = root / "client"
            client.mkdir()
            script = ROOT / "webapp/scripts/smoke-package-client.py"
            output = run(
                [
                    "docker",
                    "run",
                    "--rm",
                    "--network",
                    network,
                    "--read-only",
                    "--tmpfs",
                    "/tmp:uid=1000,gid=1000",
                    "--tmpfs",
                    "/var/tmp:uid=1000,gid=1000",
                    "-e",
                    "READ_USERNAME=machine",
                    "-e",
                    "READ_SECRET=" + password,
                    "-e",
                    "PACKAGE_KIND=" + os.environ.get("PACKAGE_KIND", "apt"),
                    "-v",
                    str(client) + ":/client",
                    "-v",
                    str(root / "edge/cert.pem") + ":/ca.pem:ro",
                    "-v",
                    str(root / "mirror/repository/archive-key.asc") + ":/public.asc:ro",
                    "-v",
                    str(script) + ":/client-smoke.py:ro",
                    "--entrypoint",
                    "python3",
                    WORKER,
                    "/client-smoke.py",
                ]
            )
            print(output)

        run(["docker", "rm", "-f", name])
        containers.remove(name)
        render(root, "basic", False)
        name, get = start_nginx(root)
        assert get("/package.deb")[0] == 200
        run(["docker", "rm", "-f", name])
        containers.remove(name)
        print(
            "TLS BASIC AUTH, OPTIONAL DISABLE, HEAD/RANGE AND SYMLINK CONFINEMENT PASSED"
        )
        database_name = container(
            [
                "--network",
                network,
                "--network-alias",
                "database",
                "-e",
                "POSTGRES_HOST_AUTH_METHOD=trust",
                "-e",
                "POSTGRES_DB=repokiln_test",
                "-p",
                "127.0.0.1::5432",
                "postgres:18-bookworm",
            ]
        )
        for _ in range(30):
            if (
                subprocess.run(
                    ["docker", "exec", database_name, "pg_isready", "-U", "postgres"],
                    stdout=subprocess.DEVNULL,
                ).returncode
                == 0
            ):
                break
            time.sleep(0.3)
        dburl = "postgresql+psycopg://postgres@database:5432/repokiln_test"
        run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                network,
                "-e",
                "DATABASE_URL=" + dburl,
                "--entrypoint",
                "alembic",
                APP,
                "-c",
                "/app/alembic.ini",
                "upgrade",
                "head",
            ]
        )
        port = run(["docker", "port", database_name, "5432/tcp"]).split(":")[-1]
        engine, sessions = database(
            "postgresql+psycopg://postgres@127.0.0.1:" + port + "/repokiln_test"
        )
        identifier = str(uuid.uuid4())
        secret = secrets.token_urlsafe(32)
        caller = secrets.token_urlsafe(32)
        credential_id = str(uuid.uuid4())
        with sessions.begin() as db:
            db.add(
                Repository(
                    id=identifier,
                    key="debian-13",
                    name="debian-13",
                    kind="apt",
                    config_hash="a" * 64,
                    config={"access": {"enabled": True, "mode": "managedTokens"}},
                )
            )
            db.flush()
            db.add(
                Credential(
                    id=credential_id,
                    name="fixture",
                    purpose="download",
                    repositories=[identifier],
                    actor="fixture",
                    verifier=__import__("hashlib").sha256(secret.encode()).hexdigest(),
                    expires_at=now() + timedelta(hours=1),
                )
            )
        (root / "callers/debian-13").mkdir(parents=True)
        (root / "callers/debian-13/token").write_text(caller)
        (root / "credentials/token").write_text(caller)
        authorizer = container(
            [
                "--network",
                network,
                "--network-alias",
                "test-download-auth",
                "--read-only",
                "-e",
                "DATABASE_URL=" + dburl,
                "-v",
                str(root / "callers") + ":/auth-callers:ro",
                APP,
                "authorize",
            ]
        )
        for _ in range(30):
            ready = subprocess.run(
                [
                    "docker",
                    "exec",
                    authorizer,
                    "python",
                    "-c",
                    "from urllib.request import urlopen;urlopen('http://127.0.0.1:8082/healthz')",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if ready.returncode == 0:
                break
            time.sleep(0.2)
        render(root, "managedTokens")
        name, get = start_nginx(root)
        assert get("/package.deb")[0] == 401
        assert get("/package.deb", basic(credential_id, secret))[0] == 200
        with sessions.begin() as db:
            db.get(Credential, credential_id).revoked_at = now()
        assert get("/package.deb", basic(credential_id, secret))[0] == 401
        run(["docker", "rm", "-f", authorizer])
        containers.remove(authorizer)
        assert get("/package.deb", basic(credential_id, secret))[0] in (500, 502, 503)
        engine.dispose()
        print("TLS MANAGED AUTH, REVOCATION AND FAIL-CLOSED BACKEND OUTAGE PASSED")
finally:
    for name in containers:
        subprocess.run(
            ["docker", "rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    subprocess.run(
        ["docker", "network", "rm", network],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
