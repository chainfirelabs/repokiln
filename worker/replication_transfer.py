"""One-shot, locked snapshot/replica workers. Never copy credentials or signing keys."""

import fcntl
import hashlib
import json
import os
import re
import shutil
import ssl
import tempfile
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path, PurePosixPath

from package_retention import is_pacman_package

MAX_MANIFEST = 64 * 1024 * 1024
MAX_FILES = 500000
MAX_BYTES = 1024**4


def event(stage, **fields):
    print(
        "REPOKILN_EVENT "
        + json.dumps({"version": 1, "stage": stage, "status": "running", **fields}),
        flush=True,
    )


def safe_path(value):
    p = PurePosixPath(value)
    if (
        not value
        or p.is_absolute()
        or str(p) != value
        or any(x in ("..", ".") or x.startswith(".") for x in p.parts)
        or "\\" in value
        or "\x00" in value
    ):
        raise ValueError("Unsafe replicated file path")
    if p.name.endswith((".key", ".pem", ".pfx", ".p12")) or p.name in (
        "htpasswd",
        "private.key",
    ):
        raise ValueError("Credential-like file in repository tree")
    return p


def digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fingerprint(path):
    info = path.stat()
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def copy_independent(source, destination):
    # CoW clones preserve isolation without copying bytes when the filesystem supports it.
    with source.open("rb") as src, destination.open("xb") as dst:
        try:
            fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())  # Linux FICLONE
            return
        except OSError:
            pass
    shutil.copyfile(source, destination)


def read_cache(path):
    if path.is_symlink():
        raise ValueError("Unsafe replication cache")
    try:
        if path.stat().st_size > MAX_MANIFEST * 4:
            return {}
        value = json.loads(path.read_text())
        return value if isinstance(value, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def content_root(root):
    path = root / "repository"
    if path.is_symlink():
        resolved = path.resolve(strict=True)
        if (root / ".generations").is_symlink() or resolved.parent != (
            root / ".generations"
        ).resolve():
            raise ValueError("Unsafe publication root")
        return resolved
    if not path.is_dir():
        raise ValueError("Repository has not been published")
    return path


def verify(config, root):
    import validate_repository

    result = validate_repository.check(config, root)
    if result["status"] != "references_checked":
        raise ValueError("Repository metadata/reference validation failed")
    if (
        config["type"] in ("apt", "apk")
        and result["signature"] != "verified_against_configured_trust"
    ):
        raise ValueError("Configure trusted repository signing keys before replicating")
    if (
        config["type"] == "pacman"
        and result["signature"] != "packages_verified_against_configured_trust"
    ):
        raise ValueError("Pacman packages require trusted signatures")
    if config["type"] == "apt":
        import package_retention as metadata

        content = root / "repository"
        for suite in config["apt"]["suites"]:
            for component in config["apt"]["components"]:
                for arch in dict.fromkeys([*config["apt"]["architectures"], "all"]):
                    base = content / "dists" / suite / component / ("binary-" + arch)
                    index = next(
                        (
                            base / ("Packages" + suffix)
                            for suffix in (".xz", ".gz", ".bz2", ".zst", "")
                            if (base / ("Packages" + suffix)).is_file()
                        ),
                        None,
                    )
                    if index:
                        for fields in metadata.paragraphs(index):
                            path = metadata.package_file(
                                content,
                                metadata.relative_path(
                                    fields["Filename"], encoded=True
                                ),
                            )
                            metadata.verify_index(
                                path, "sha256", fields["SHA256"], int(fields["Size"])
                            )
                if config["apt"].get("source"):
                    base = content / "dists" / suite / component / "source"
                    index = next(
                        (
                            base / ("Sources" + suffix)
                            for suffix in (".xz", ".gz", ".bz2", ".zst", "")
                            if (base / ("Sources" + suffix)).is_file()
                        ),
                        None,
                    )
                    if index:
                        for fields in metadata.paragraphs(index):
                            for record in fields["Checksums-Sha256"].splitlines():
                                if record.strip():
                                    checksum, size, filename = record.split()
                                    path = metadata.package_file(
                                        content,
                                        metadata.relative_path(
                                            fields["Directory"] + "/" + filename,
                                            encoded=True,
                                        ),
                                    )
                                    metadata.verify_index(
                                        path, "sha256", checksum, int(size)
                                    )
    if config["type"] == "rpm":
        import subprocess

        keys = config.get("rpm", {}).get("signingKeys")
        if not keys:
            raise ValueError("Configure trusted RPM signingKeys before replicating")
        with tempfile.TemporaryDirectory(prefix="replica-rpm-") as tmp:
            keyfile = Path(tmp) / "keys.asc"
            keyfile.write_text(keys)
            db = Path(tmp) / "rpmdb"
            db.mkdir()
            subprocess.run(
                ["rpm", "--dbpath", str(db), "--initdb"],
                check=True,
                capture_output=True,
                timeout=30,
            )
            subprocess.run(
                ["rpm", "--dbpath", str(db), "--import", str(keyfile)],
                check=True,
                capture_output=True,
                timeout=30,
            )
            for package in (root / "repository").rglob("*.rpm"):
                output = subprocess.run(
                    [
                        "rpmkeys",
                        "--dbpath",
                        str(db),
                        "--checksig",
                        "--verbose",
                        str(package),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=60,
                ).stdout.decode()
                signatures = [
                    line for line in output.splitlines() if "Signature" in line
                ]
                if not signatures or not all(
                    re.search(r":\s+OK\s*$", line) for line in signatures
                ):
                    raise ValueError("Unsigned RPM package")


def sync_file(path):
    with path.open("rb") as stream:
        os.fsync(stream.fileno())


def atomic_json(path, data):
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True))
    sync_file(tmp)
    os.replace(tmp, path)


def cleanup_staging(parent, prefix):
    # Caller holds the repository writer lock. No legitimate local transfer is active.
    for path in parent.iterdir():
        if path.name.startswith(prefix):
            if path.is_symlink() or not path.is_dir():
                raise ValueError("Unsafe abandoned staging path")
            shutil.rmtree(path)


def snapshot(root, generation, config):
    uuid.UUID(generation)
    store = root / ".replication"
    if store.is_symlink():
        raise ValueError("Unsafe snapshot store")
    store.mkdir(exist_ok=True)
    cleanup_staging(store, ".build-")
    destination = store / generation
    if destination.is_symlink():
        raise ValueError("Unsafe snapshot destination")
    if destination.exists():
        if not (destination / "manifest.json").is_file():
            raise ValueError("Incomplete snapshot")
        return
    snapshots = sorted(
        [p for p in store.iterdir() if p.is_dir() and not p.name.startswith(".")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    # Keep the last successful snapshot while building its successor. Aged transfers
    # restart from the current generation if their files have been reclaimed.
    for old in snapshots[1:]:
        if old.is_symlink():
            raise ValueError("Unsafe snapshot directory")
        shutil.rmtree(old)
    source = content_root(root)
    previous = snapshots[0] if snapshots else None
    cached = read_cache(previous / ".source-cache.json") if previous else {}
    next_cache = {}
    with tempfile.TemporaryDirectory(prefix=".build-", dir=store) as tmp:
        base = Path(tmp)
        files = base / "files"
        files.mkdir()
        manifest = {
            "version": 1,
            "generation": generation,
            "kind": config["type"],
            "files": [],
        }
        total = 0
        for directory, dirs, names in os.walk(source, followlinks=False):
            for name in dirs:
                if (Path(directory) / name).is_symlink():
                    raise ValueError("Symlink in published tree")
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in sorted(names):
                if name.startswith("."):
                    continue
                src = Path(directory) / name
                rel = src.relative_to(source).as_posix()
                safe_path(rel)
                if src.is_symlink() or not src.is_file():
                    raise ValueError("Non-regular publication file")
                total += src.stat().st_size
                if total > MAX_BYTES or len(manifest["files"]) >= MAX_FILES:
                    raise ValueError("Snapshot size limit exceeded")
                dst = files / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                old = cached.get(rel, {})
                prior = previous / "files" / rel if previous else None
                source_stat = fingerprint(src)
                if (
                    prior
                    and prior.is_file()
                    and not prior.is_symlink()
                    and old.get("source") == source_stat
                    and old.get("copy") == fingerprint(prior)
                ):
                    # Only a previous immutable snapshot is linked, never the live tree.
                    os.link(prior, dst)
                    checksum = old["sha256"]
                else:
                    copy_independent(src, dst)
                    checksum = digest(dst)
                if fingerprint(src) != source_stat:
                    raise ValueError("Published source changed during snapshot")
                sync_file(dst)
                next_cache[rel] = {
                    "source": source_stat,
                    "copy": fingerprint(dst),
                    "sha256": checksum,
                }
                manifest["files"].append(
                    {"path": rel, "size": dst.stat().st_size, "sha256": checksum}
                )
                if len(manifest["files"]) % 1000 == 0:
                    event("snapshot", files=len(manifest["files"]), bytes=total)
        # Validate the copy without attempting a nested lock on the live mirror.
        (base / ".repo-sync.lock").touch()
        (base / "repository").symlink_to("files", target_is_directory=True)
        # validator intentionally only accepts hosted-style symlinks; validate physical tree instead.
        (base / "repository").unlink()
        files.rename(base / "repository")
        verify(config, base)
        (base / "repository").rename(files)
        (base / ".repo-sync.lock").unlink()
        manifest["bytes"] = total
        encoded = json.dumps(manifest).encode()
        if len(encoded) > MAX_MANIFEST:
            raise ValueError("Manifest too large")
        atomic_json(base / ".source-cache.json", next_cache)
        (base / "manifest.json").write_bytes(encoded)
        sync_file(base / "manifest.json")
        os.rename(base, destination)
        # TemporaryDirectory tolerates a renamed directory.
    event("snapshot_complete", files=len(manifest["files"]), bytes=total)
    # Bounded immutable snapshot retention. Expired transfers must restart from current.
    snapshots = sorted(
        [p for p in store.iterdir() if p.is_dir() and not p.name.startswith(".")],
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for old in snapshots[2:]:
        if old.is_symlink():
            raise ValueError("Unsafe snapshot directory")
        shutil.rmtree(old)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise ValueError("Replication redirects are forbidden")


class Client:
    def __init__(self):
        from urllib.parse import urlsplit

        self.origin = os.environ["REPLICATION_PRIMARY_URL"].rstrip("/")
        parsed = urlsplit(self.origin)
        if (
            parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("Primary must be an HTTPS origin")
        token = os.environ["REPLICATION_TOKEN"]
        if len(token) < 32:
            raise ValueError("Invalid peer credential")
        self.auth = "Bearer rpl_" + os.environ["REPLICATION_PEER_ID"] + "." + token
        context = ssl.create_default_context(
            cafile=os.environ.get("REPLICATION_CA") or None
        )
        self.http = urllib.request.build_opener(
            urllib.request.ProxyHandler({}),
            NoRedirect(),
            urllib.request.HTTPSHandler(context=context),
        )

    def get(self, route):
        request = urllib.request.Request(
            self.origin + route, headers={"Authorization": self.auth}
        )
        for attempt in range(6):
            try:
                return self.http.open(request, timeout=60)
            except urllib.error.HTTPError as error:
                if error.code not in (429, 502, 503, 504) or attempt == 5:
                    error.close()
                    raise
                delay = min(2**attempt, 30)
                retry_after = (
                    error.headers.get("Retry-After", "") if error.headers else ""
                )
                if len(retry_after) <= 10 and retry_after.isdecimal():
                    delay = min(max(delay, int(retry_after)), 30)
                status = error.code
                error.close()
                # Never log URLs or headers: peer credentials must stay private.
                print(
                    f"Replication request returned HTTP {status}; retrying in {delay}s",
                    flush=True,
                )
                time.sleep(delay)

    def authorized(self, repository, generation):
        with self.get("/api/v1/replication/changes?wait=0") as response:
            data = json.loads(response.read(4 * 1024 * 1024))
        return any(i["repository"] == repository for i in data["items"])


def receive(root, generation, repository, config, client):
    uuid.UUID(generation)
    uuid.UUID(repository)
    if not client.authorized(repository, generation):
        raise ValueError("Assignment/generation no longer authorized")
    baseurl = "/api/v1/replication/content/" + repository + "/" + generation + "/"
    with client.get(baseurl + "manifest.json") as response:
        raw = response.read(MAX_MANIFEST + 1)
    if len(raw) > MAX_MANIFEST:
        raise ValueError("Manifest too large")
    manifest = json.loads(raw)
    if (
        manifest.get("version") != 1
        or manifest.get("generation") != generation
        or manifest.get("kind") != config["type"]
    ):
        raise ValueError("Incompatible manifest")
    records = manifest.get("files", [])
    if not records or len(records) > MAX_FILES:
        raise ValueError("Invalid manifest file count")
    seen, total = set(), 0
    for record in records:
        safe_path(record["path"])
        if (
            record["path"] in seen
            or not isinstance(record["size"], int)
            or record["size"] < 0
        ):
            raise ValueError("Invalid manifest file")
        seen.add(record["path"])
        total += record["size"]
        if len(record["sha256"]) != 64 or any(
            c not in "0123456789abcdef" for c in record["sha256"]
        ):
            raise ValueError("Invalid digest")
    if total > MAX_BYTES:
        raise ValueError("Transfer size limit exceeded")
    cleanup_staging(root, ".replica-")
    versions = root / ".generations"
    if versions.is_symlink():
        raise ValueError("Unsafe generation store")
    versions.mkdir(exist_ok=True)
    current = root / "repository"
    if current.exists() and not current.is_symlink():
        raise ValueError(
            "Replica destination already has an in-place repository; migrate it explicitly"
        )
    previous = content_root(root) if current.exists() else None
    cached = read_cache(root / ".replica-cache.json")
    if not previous or cached.get("generation") != previous.name:
        cached = {}
    next_cache = {}
    destination = versions / generation
    if destination.is_symlink():
        raise ValueError("Unsafe replica generation")
    if destination.exists() and not (destination / ".replication-complete").is_file():
        raise ValueError("Generation exists without verified completion marker")
    with tempfile.TemporaryDirectory(prefix=".replica-", dir=root) as tmp:
        stage = Path(tmp)
        files = stage / "repository"
        files.mkdir()
        (stage / ".repo-sync.lock").touch()
        transferred = 0
        for index, record in enumerate(records):
            rel = record["path"]
            dst = files / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            prior = previous / rel if previous else None
            if (
                prior
                and prior.is_file()
                and not prior.is_symlink()
                and prior.stat().st_size == record["size"]
                and (
                    cached.get("files", {}).get(rel)
                    == {"stat": fingerprint(prior), "sha256": record["sha256"]}
                    or digest(prior) == record["sha256"]
                )
            ):
                os.link(prior, dst)
            else:
                from urllib.parse import quote

                with (
                    client.get(baseurl + "files/" + quote(rel, safe="/")) as response,
                    dst.open("xb") as stream,
                ):
                    remaining = record["size"]
                    while remaining:
                        chunk = response.read(min(1024 * 1024, remaining))
                        if not chunk:
                            raise ValueError("Truncated file")
                        stream.write(chunk)
                        remaining -= len(chunk)
                        transferred += len(chunk)
                    if response.read(1):
                        raise ValueError("Oversized file")
                sync_file(dst)
                if digest(dst) != record["sha256"]:
                    raise ValueError("File checksum mismatch")
            next_cache[rel] = {"stat": fingerprint(dst), "sha256": record["sha256"]}
            if index % 100 == 0:
                event(
                    "replication_download",
                    files=index + 1,
                    total_files=len(records),
                    bytes=transferred,
                    total_bytes=total,
                )
        verify(config, stage)
        # Carry old immutable package/by-hash URLs through the grace period. Never overwrite new metadata.
        grace = max(1, int(config.get("retention", {}).get("days", 7))) * 86400
        retained = {}
        if previous:
            statefile = previous / ".replication-retention.json"
            oldstate = json.loads(statefile.read_text()) if statefile.exists() else {}
            for directory, dirs, names in os.walk(previous, followlinks=False):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for name in names:
                    src = Path(directory) / name
                    rel = src.relative_to(previous).as_posix()
                    if rel in seen or not (
                        rel.startswith("pool/")
                        or "/by-hash/" in rel
                        or rel.endswith((".rpm", ".apk"))
                        or (
                            config["type"] == "pacman"
                            and is_pacman_package(Path(rel).name)
                        )
                        or rel.startswith("repodata/")
                    ):
                        continue
                    since = oldstate.get(rel, time.time())
                    if time.time() - since >= grace:
                        continue
                    safe_path(rel)
                    if src.is_symlink() or not src.is_file():
                        raise ValueError("Unsafe retained file")
                    dst = files / rel
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.link(src, dst)
                    retained[rel] = since
        atomic_json(files / ".replication-retention.json", retained)
        (files / ".replication-complete").write_text(generation)
        sync_file(files / ".replication-complete")
        if not client.authorized(repository, generation):
            raise ValueError("Assignment revoked before activation")
        if not destination.exists():
            os.rename(files, destination)
        link = root / (".activate-" + str(uuid.uuid4()))
        link.symlink_to(".generations/" + generation, target_is_directory=True)
        os.replace(link, current)
        atomic_json(
            root / ".replica-cache.json",
            {"generation": generation, "files": next_cache},
        )
    # Keep the current and one previous complete version for rollback; old package paths are in current.
    for old in versions.iterdir():
        if (
            old.is_dir()
            and not old.is_symlink()
            and old != destination
            and old != previous
        ):
            shutil.rmtree(old)
    event("replication_complete", files=len(records), bytes=transferred)


def main():
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["snapshot", "replicate"])
    parser.add_argument("--generation", required=True)
    parser.add_argument("--repository", default="")
    args = parser.parse_args()
    config = json.loads(Path("/config/repository.json").read_text())
    root = Path("/mirror")
    if (root / ".repo-sync.lock").is_symlink():
        raise ValueError("Unsafe writer lock")
    with (root / ".repo-sync.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("Replication rejected: repository writer is busy", flush=True)
            raise SystemExit(75)
        os.utime(root / ".repo-sync.lock", None)
        if args.operation == "snapshot":
            snapshot(root, args.generation, config)
        else:
            receive(root, args.generation, args.repository, config, Client())


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        # urllib exception strings can contain sensitive headers; keep worker failure sanitized.
        if isinstance(error, urllib.error.HTTPError):
            reason = f"HTTP {error.code}"
        else:
            reason = str(error)[:200] if type(error) is ValueError else type(error).__name__
        print(
            "Replication failed: " + reason,
            flush=True,
        )
        raise SystemExit(1)
