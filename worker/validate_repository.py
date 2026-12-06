"""Read-only metadata/reference checks; scope and signature trust are explicit."""

from datetime import datetime, timezone
import fcntl
import json
from pathlib import Path
import re
import subprocess
import tempfile

import package_retention


def check(config, root=Path("/mirror")):
    content = root / "repository"
    result = {
        "scope": "index_checksums_and_referenced_file_presence",
        "status": "unavailable",
        "signature": "not_configured",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
    before = (
        (root / ".repo-sync.lock").stat().st_mtime_ns
        if (root / ".repo-sync.lock").exists()
        else None
    )
    with (root / ".repo-sync.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            result["status"] = "busy"
            return result
        fcntl.flock(lock, fcntl.LOCK_UN)
    if content.is_symlink():
        resolved = content.resolve(strict=True)
        if (root / ".generations").is_symlink() or resolved.parent != (
            root / ".generations"
        ).resolve():
            raise ValueError("Unsafe publication root")
        content = resolved
    refs = package_retention.current_references(config, content)
    result["referenced_files"] = len(refs)
    if config["type"] == "apt":
        with tempfile.TemporaryDirectory(prefix="validate-") as temporary:
            keyring = Path("/usr/share/keyrings/debian-archive-keyring.gpg")
            custom = config.get("apt", {}).get("signingKeys")
            expected = (
                config.get("publishing", {}).get("signingFingerprint")
                if config.get("mode") == "hosted"
                else None
            )
            if config.get("mode") == "hosted" and not expected:
                keyring = None
            elif custom or expected:
                if expected and not re.fullmatch("[A-Fa-f0-9]{40,64}", expected):
                    raise ValueError("Invalid expected fingerprint")
                source = (
                    custom.encode()
                    if custom
                    else (content / "archive-key.asc").read_bytes()
                )
                keyring = Path(temporary) / "trusted.gpg"
                subprocess.run(
                    ["gpg", "--batch", "--yes", "--dearmor", "--output", str(keyring)],
                    input=source,
                    check=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=30,
                )
            if keyring:
                for suite in config["apt"]["suites"]:
                    base = content / "dists" / suite
                    signature = (
                        ["--keyring", str(keyring), str(base / "InRelease")]
                        if (base / "InRelease").exists()
                        else [
                            "--keyring",
                            str(keyring),
                            str(base / "Release.gpg"),
                            str(base / "Release"),
                        ]
                    )
                    output = subprocess.run(
                        ["gpgv", "--status-fd", "1", *signature],
                        check=True,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        timeout=30,
                    ).stdout.decode()
                    if expected and not any(
                        expected.upper() in (line.split()[2], line.split()[-1])
                        for line in output.splitlines()
                        if line.startswith("[GNUPG:] VALIDSIG ")
                    ):
                        raise ValueError("Unexpected signing key")
                result["signature"] = "verified_against_configured_trust"
    if config["type"] == "pacman":
        import pacman_repository

        result["referenced_files"] = pacman_repository.validate(config, content)
        result["scope"] = "pacman_package_checksums_identities_and_signatures"
        result["signature"] = "packages_verified_against_configured_trust"
        result["database_signatures_required"] = config["pacman"].get(
            "requireDatabaseSignature", False
        )
    if config["type"] == "apk":
        import apk_repository

        result["referenced_files"] = apk_repository.validate(config, content)
        result["signature"] = "verified_against_configured_trust"
    after = (root / ".repo-sync.lock").stat().st_mtime_ns
    with (root / ".repo-sync.lock").open("rb") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(lock, fcntl.LOCK_UN)
        except BlockingIOError:
            result["status"] = "changed_during_check"
            return result
    result["status"] = (
        "references_checked"
        if before == after and content.resolve() == (root / "repository").resolve()
        else "changed_during_check"
    )
    return result


def main():
    try:
        result = check(json.loads(Path("/config/repository.json").read_text()))
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        result = {
            "status": "failed",
            "scope": "metadata_reference_check",
            "signature": "not_verified",
        }
    print(
        "REPOKILN_EVENT "
        + json.dumps(
            {
                "version": 1,
                "stage": "validation",
                "status": result["status"],
                "validation": result,
            }
        ),
        flush=True,
    )
    if result["status"] != "references_checked":
        raise SystemExit(1)
