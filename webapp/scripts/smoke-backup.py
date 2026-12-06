"""Exercise a disposable PostgreSQL dump/restore; never connects to configured databases."""

from pathlib import Path
from datetime import timedelta
import hashlib
import os
import secrets
import subprocess
import sys
import time
import zlib
import uuid

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "webapp"))
from sqlalchemy import select
from repokiln_app.db import (
    database,
    Repository,
    Run,
    Attempt,
    LogChunk,
    Credential,
    now,
)

name = "repokiln-restore-" + secrets.token_hex(4)


def command(args, **kwargs):
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
    ).stdout


try:
    command(
        [
            "docker",
            "run",
            "-d",
            "--rm",
            "--name",
            name,
            "-e",
            "POSTGRES_HOST_AUTH_METHOD=trust",
            "-e",
            "POSTGRES_DB=repokiln_test",
            "-p",
            "127.0.0.1::5432",
            "postgres:18-bookworm",
        ]
    )
    for _ in range(40):
        if (
            subprocess.run(
                ["docker", "exec", name, "pg_isready", "-U", "postgres"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        ):
            break
        time.sleep(0.25)
    address = command(["docker", "port", name, "5432/tcp"]).decode().strip()
    url = "postgresql+psycopg://postgres@" + address + "/repokiln_test"
    command(
        [
            sys.executable,
            "-m",
            "alembic",
            "-c",
            str(ROOT / "webapp/alembic.ini"),
            "upgrade",
            "head",
        ],
        env={**os.environ, "DATABASE_URL": url, "PYTHONPATH": str(ROOT / "webapp")},
        cwd=ROOT,
    )
    engine, sessions = database(url)
    content = b"archived fixture log\n"
    with sessions.begin() as db:
        repo = Repository(
            id=str(uuid.uuid4()),
            key="restore-fixture",
            name="restore-fixture",
            kind="apt",
            config={},
            config_hash="a" * 64,
        )
        db.add(repo)
        db.flush()
        run = Run(
            repository_id=repo.id,
            operation="sync",
            origin="external",
            state="succeeded",
            config_hash=repo.config_hash,
        )
        db.add(run)
        db.flush()
        attempt = Attempt(
            run_id=run.id,
            pod_uid="restore-fixture-pod",
            pod_name="fixture",
            state="Succeeded",
        )
        db.add(attempt)
        db.flush()
        db.add(
            LogChunk(
                attempt_id=attempt.id,
                content="",
                compressed=zlib.compress(content),
                checksum=hashlib.sha256(content).hexdigest(),
            )
        )
        db.add(
            Credential(
                name="restore-fixture",
                verifier=hashlib.sha256(b"not-a-real-secret").hexdigest(),
                actor="fixture",
                purpose="download",
                repositories=[repo.id],
                expires_at=now() + timedelta(days=1),
            )
        )
    engine.dispose()
    dump = command(
        ["docker", "exec", name, "pg_dump", "-U", "postgres", "-Fc", "repokiln_test"]
    )
    command(
        ["docker", "exec", name, "createdb", "-U", "postgres", "repokiln_restored_test"]
    )
    command(
        [
            "docker",
            "exec",
            "-i",
            name,
            "pg_restore",
            "-U",
            "postgres",
            "--exit-on-error",
            "-d",
            "repokiln_restored_test",
        ],
        input=dump,
    )
    engine, sessions = database(
        url.replace("/repokiln_test", "/repokiln_restored_test")
    )
    with sessions() as db:
        assert db.scalar(select(Run)).state == "succeeded"
        chunk = db.scalar(select(LogChunk))
        assert zlib.decompress(chunk.compressed) == content
        assert hashlib.sha256(content).hexdigest() == chunk.checksum
        assert (
            db.scalar(select(Credential)).verifier
            == hashlib.sha256(b"not-a-real-secret").hexdigest()
        )
    engine.dispose()
    print(
        "POSTGRESQL DUMP/RESTORE PRESERVES HISTORY, COMPRESSED LOGS AND CREDENTIAL VERIFIERS"
    )
finally:
    subprocess.run(
        ["docker", "rm", "-f", name],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
