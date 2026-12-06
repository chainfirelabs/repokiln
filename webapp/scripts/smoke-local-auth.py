"""Local-only login in the real read-only API image, with a disposable database."""

import os
import secrets
import subprocess
import time
from http.cookies import SimpleCookie

import httpx

IMAGE = os.environ.get("WEBAPP_IMAGE", "repokiln-webapp:v0.3.0-dev")
network = "repokiln-local-auth-" + secrets.token_hex(4)
containers = []


def run(args, **kwargs):
    result = subprocess.run(
        args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
    )
    return result.stdout.decode().strip()


def start(args):
    name = "repokiln-local-smoke-" + secrets.token_hex(4)
    containers.append(name)
    run(["docker", "run", "-d", "--rm", "--name", name, "--network", network, *args])
    return name


def cookie(response):
    values = SimpleCookie()
    for value in response.headers.get_list("set-cookie"):
        values.load(value)
    assert values["__Host-repokiln"]["secure"] and values["__Host-repokiln"]["httponly"]
    return "__Host-repokiln=" + values["__Host-repokiln"].value


try:
    run(["docker", "network", "create", network])
    postgres = start(
        [
            "--network-alias",
            "database",
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            "POSTGRES_DB=repokiln_test",
            "postgres:18-bookworm",
        ]
    )
    for _ in range(40):
        try:
            run(["docker", "exec", postgres, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"])
            break
        except subprocess.CalledProcessError:
            time.sleep(0.25)
    database = "postgresql+psycopg://postgres@database/repokiln_test"
    run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            network,
            "--read-only",
            "--tmpfs",
            "/tmp:uid=1000,gid=1000",
            "-e",
            "DATABASE_URL=" + database,
            "--entrypoint",
            "python",
            IMAGE,
            "-m",
            "alembic",
            "-c",
            "/app/alembic.ini",
            "upgrade",
            "head",
        ]
    )
    initial, replacement = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
    application = start(
        [
            "--read-only",
            "--memory",
            "512m",
            "--tmpfs",
            "/tmp:uid=1000,gid=1000",
            "-p",
            "127.0.0.1::8080",
            "-e",
            "DATABASE_URL=" + database,
            "-e",
            "PUBLIC_URL=https://repokiln.example.com",
            "-e",
            "LOCAL_ADMIN_ENABLED=true",
            "-e",
            "OIDC_ENABLED=false",
            "-e",
            "LOCAL_ADMIN_PASSWORD=" + initial,
            "-e",
            "SESSION_SECRET=" + secrets.token_urlsafe(48),
            IMAGE,
        ]
    )
    address = run(["docker", "port", application, "8080/tcp"])
    with httpx.Client(
        base_url="http://" + address, timeout=15, trust_env=False
    ) as client:
        for _ in range(60):
            try:
                if client.get("/readyz").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(0.25)
        else:
            raise AssertionError("API readiness failed")
        assert client.get("/auth/options").json() == {
            "localEnabled": True,
            "oidcEnabled": False,
        }
        assert client.get("/auth/login").status_code == 404
        assert client.get("/").status_code == 200
        response = client.post(
            "/auth/local/login",
            json={"username": "admin", "password": initial},
            headers={"Origin": "https://repokiln.example.com"},
        )
        assert response.status_code == 200, response.status_code
        old_cookie = cookie(response)
        # These requests model the trusted ingress-to-API HTTP hop. Secure browser
        # cookies are forwarded explicitly; no insecure browser login is enabled.
        me = client.get("/api/v1/me", headers={"Cookie": old_cookie}).json()
        assert me["must_change_password"]
        assert (
            client.get(
                "/api/v1/repositories", headers={"Cookie": old_cookie}
            ).status_code
            == 403
        )
        response = client.post(
            "/auth/local/password",
            json={"current_password": initial, "new_password": replacement},
            headers={
                "Cookie": old_cookie,
                "Origin": "https://repokiln.example.com",
                "X-CSRF-Token": me["csrf"],
            },
        )
        assert response.status_code == 200, response.status_code
        current_cookie = cookie(response)
        assert current_cookie != old_cookie
        assert (
            client.get("/api/v1/me", headers={"Cookie": old_cookie}).status_code == 401
        )
        assert (
            client.get(
                "/api/v1/repositories", headers={"Cookie": current_cookie}
            ).status_code
            == 200
        )
    print(
        "READ-ONLY API IMAGE: LOCAL-ONLY LOGIN, FIRST PASSWORD CHANGE AND SESSION REVOCATION PASSED"
    )
finally:
    for container in reversed(containers):
        subprocess.run(
            ["docker", "rm", "-f", container],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    subprocess.run(
        ["docker", "network", "rm", network],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
