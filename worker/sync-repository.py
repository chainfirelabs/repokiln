#!/usr/bin/env python3
"""Sync one chart-configured APT or RPM repository, then exit."""

import argparse
import base64
import fcntl
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import unquote, urlsplit

import apk_repository
import package_retention

REDACTIONS = set()


def event(stage, status="running", **fields):
    print(
        "REPOKILN_EVENT "
        + json.dumps(
            {
                "version": 1,
                "stage": stage,
                "status": status,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                **fields,
            }
        ),
        flush=True,
    )


def register_proxy_redactions():
    """Protect inherited proxy credentials without configuring network clients."""
    for name in (
        "http_proxy",
        "https_proxy",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "all_proxy",
        "ALL_PROXY",
    ):
        value = os.environ.get(name)
        if not value:
            continue
        REDACTIONS.add(value)
        try:
            parsed = urlsplit(value)
        except ValueError:
            raise ValueError("Invalid proxy URL in environment") from None
        if parsed.username is not None:
            username = unquote(parsed.username)
            password = unquote(parsed.password or "")
            REDACTIONS.update(
                [
                    parsed.username,
                    parsed.password or "",
                    username,
                    password,
                    base64.b64encode(f"{username}:{password}".encode()).decode(),
                ]
            )


def redact(value):
    result = str(value)
    for secret in sorted(REDACTIONS, key=len, reverse=True):
        if secret:
            result = result.replace(secret, "[REDACTED]")
    from log_redaction import redact as scrub

    return scrub(result)


def run(args, **kwargs):
    command = list(map(str, args))
    print("+", redact(" ".join(command)), flush=True)
    stage = None
    if "input" in kwargs or "stdout" in kwargs:
        # Small key-conversion/signature-check commands can be captured whole.
        capture = "stdout" not in kwargs
        if capture:
            kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        result = subprocess.run(command, **kwargs)
        if capture and result.stdout:
            output = (
                result.stdout.decode(errors="replace")
                if isinstance(result.stdout, bytes)
                else result.stdout
            )
            print(redact(output), end="", flush=True)
        if result.returncode:
            raise subprocess.CalledProcessError(
                result.returncode, [redact(arg) for arg in command]
            )
        return result
    # Stream long sync logs while filtering credentials even from child errors.
    with subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        errors="replace",
    ) as process:
        for line in process.stdout:
            observed = (
                "packages"
                if "Getting: pool/" in line or (command[0] == "dnf" and ".rpm" in line)
                else "metadata"
                if "Getting: dists/" in line
                else "publishing"
                if "Moving meta files" in line
                else None
            )
            if observed and observed != stage:
                event(observed)
                stage = observed
            print(redact(line), end="", flush=True)
        code = process.wait()
    if code:
        raise subprocess.CalledProcessError(code, [redact(arg) for arg in command])
    return subprocess.CompletedProcess(command, code)


def sync_apt(config, target):
    event("metadata")
    apt = config["apt"]
    method = apk_repository.method(apt, "APT")
    selection = package_retention.AptFilter(apt)  # Validate before downloading.
    keyring = Path("/usr/share/keyrings/debian-archive-keyring.gpg")
    if apt.get("signingKeys"):
        keyring = Path("/tmp/archive-keyring.gpg")
        run(
            ["gpg", "--batch", "--yes", "--dearmor", "--output", keyring],
            input=apt["signingKeys"].encode(),
        )
    args = [
        "debmirror",
        "--method=" + method,
        "--host=" + apt["host"],
        "--root=" + apt["root"],
        "--dist=" + ",".join(apt["suites"]),
        "--section=" + ",".join(apt["components"]),
        "--arch=" + ",".join(apt["architectures"]),
        "--source" if apt.get("source", False) else "--nosource",
        "--diff=" + apt.get("diff", "use"),
        "--rsync-extra=none",
        "--ignore=^dists/.*/by-hash/",
        "--check-gpg",
        "--keyring=" + str(keyring),
        "--nocleanup" if package_retention.policy(config)[0] else "--postcleanup",
        *selection.debmirror_args(),
        "--verbose",
        str(target),
    ]
    run(args)


def sync_rpm(config, target):
    import rpm_repository

    return rpm_repository.sync(config, target, event, run)


def sync_repository(config, target):
    package_retention.policy(config)  # Validate before starting a download.
    if config["type"] == "pacman":
        import pacman_repository

        pacman_repository.sync(config, target, event)
        references = pacman_repository.referenced(config, target)
    elif config["type"] == "apk":
        apk_repository.sync(config, target, event)
        references = apk_repository.referenced(config, target)
    else:
        references = {"apt": sync_apt, "rpm": sync_rpm}[config["type"]](config, target)
    event("cleanup")
    if config["type"] == "apt":
        import apt_by_hash

        apt_by_hash.cleanup(config, target)
    summary = package_retention.cleanup(config, target, references)
    if summary:
        event("cleanup", "succeeded", retention=summary)


def main():
    register_proxy_redactions()
    os.environ["HOME"] = "/tmp"
    os.environ["GNUPGHOME"] = "/tmp/gnupg"
    Path("/tmp/gnupg").mkdir(mode=0o700, exist_ok=True)
    config = json.loads(Path("/config/repository.json").read_text())
    target = Path("/mirror/repository")
    target.mkdir(parents=True, exist_ok=True)
    with open("/mirror/.repo-sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            event("lock", "blocked")
            print(
                "Sync rejected: another sync holds the repository write lock",
                file=sys.stderr,
                flush=True,
            )
            raise SystemExit(75) from None
        print(f"Starting {config['name']} ({config['type']})", flush=True)
        sync_repository(config, target)
        event("complete", "succeeded")
        print(f"Completed {config['name']}", flush=True)


if __name__ == "__main__":
    try:
        parser = argparse.ArgumentParser(
            description="Sync a repository once or run the optional trigger API"
        )
        parser.add_argument("--serve-trigger", action="store_true")
        parser.add_argument("--publish", action="store_true")
        parser.add_argument("--intake", action="store_true")
        parser.add_argument("--serve-spool", action="store_true")
        parser.add_argument("--cleanup-spool", action="store_true")
        parser.add_argument("--validate", action="store_true")
        arguments = parser.parse_args()
        register_proxy_redactions()
        from log_spool import install

        install(redact)
        if arguments.serve_spool:
            from log_spool import serve

            serve()
        elif arguments.cleanup_spool:
            from log_spool import cleanup

            cleanup(
                Path("/mirror/.log-spool"),
                json.loads(Path("/publication/manifest.json").read_text()),
            )
        elif arguments.validate:
            from validate_repository import main as validate_main

            validate_main()
        elif arguments.publish:
            from hosted_repository import main as publish_main

            publish_main()
        elif arguments.intake:
            from hosted_repository import intake

            intake(json.loads(Path("/config/repository.json").read_text()))
        elif arguments.serve_trigger:
            from trigger_api import serve

            serve()
        else:
            main()
    except (
        OSError,
        ValueError,
        KeyError,
        RuntimeError,
        subprocess.CalledProcessError,
    ) as error:
        event("sync", "failed")
        print(redact(f"Sync failed: {error}"), file=sys.stderr, flush=True)
        sys.exit(1)
