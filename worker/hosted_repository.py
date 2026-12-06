"""Bounded package intake and signed, generation-based hosted publication."""

import fcntl
import gzip
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HEX = re.compile(r"^[a-f0-9]{64}$")


def command(args, **kwargs):
    result = subprocess.run(
        list(map(str, args)),
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=120,
        **kwargs,
    )
    return result.stdout


def inspect_package(path, kind):
    if kind == "apt":
        values = (
            command(["dpkg-deb", "-f", path, "Package", "Version", "Architecture"])
            .decode()
            .splitlines()
        )
        fields = dict(line.split(": ", 1) for line in values if ": " in line)
        name, version, architecture = (
            fields.get(key, "") for key in ("Package", "Version", "Architecture")
        )
    else:
        Path("/tmp/rpm-query").mkdir(exist_ok=True)
        values = (
            command(
                [
                    "rpm",
                    "--dbpath",
                    "/tmp/rpm-query",
                    "-qp",
                    "--queryformat",
                    "%{NAME}\n%{EPOCHNUM}:%{VERSION}-%{RELEASE}\n%{ARCH}\n",
                    path,
                ]
            )
            .decode()
            .splitlines()
        )
        if len(values) != 3:
            raise ValueError("Invalid RPM fields")
        name, version, architecture = values
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9+._-]{0,199}", name)
        or not re.fullmatch(r"[A-Za-z0-9.+:~_-]{1,200}", version)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", architecture)
    ):
        raise ValueError("Invalid package identity")
    return {"name": name, "version": version, "architecture": architecture}


def intake(config, root=Path("/incoming"), token_file=Path("/auth/token")):
    token = token_file.read_text().strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Invalid intake credential")
    limit = config.get("publishing", {}).get("maxUploadBytes", 536870912)
    kind = config["type"]
    if kind not in ("apt", "rpm"):
        raise ValueError("Hosted publishing supports APT and RPM only")
    extension = "deb" if kind == "apt" else "rpm"
    root.mkdir(exist_ok=True)
    uploads = threading.BoundedSemaphore(2)
    # Remove only abandoned temporary uploads after a process restart.
    for abandoned in root.glob(".upload-*"):
        if not abandoned.is_symlink() and abandoned.is_file():
            abandoned.unlink()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, status, data):
            content = json.dumps(data).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            self.reply(
                200 if self.path == "/healthz" else 404,
                {"status": "ok" if self.path == "/healthz" else "not_found"},
            )

        def do_POST(self):
            self.connection.settimeout(60)
            if self.path != "/uploads":
                self.reply(404, {"detail": "Not found"})
                return
            if not hmac.compare_digest(
                self.headers.get("X-repokiln-Caller", ""), token
            ):
                self.reply(403, {"detail": "Forbidden"})
                return
            if not uploads.acquire(blocking=False):
                self.reply(429, {"detail": "Upload capacity is busy"})
                return
            temporary = None
            started = time.monotonic()
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if (
                    length <= 0
                    or length > limit
                    or self.headers.get("Transfer-Encoding")
                ):
                    self.reply(413, {"detail": "Invalid upload size"})
                    return
                with tempfile.NamedTemporaryFile(
                    dir=root, prefix=".upload-", delete=False
                ) as output:
                    temporary = Path(output.name)
                    hasher = hashlib.sha256()
                    remaining = length
                    while remaining:
                        if time.monotonic() - started > 300:
                            raise ValueError("Upload deadline exceeded")
                        chunk = self.rfile.read(min(1048576, remaining))
                        if not chunk:
                            raise ValueError("Incomplete upload")
                        remaining -= len(chunk)
                        hasher.update(chunk)
                        output.write(chunk)
                    output.flush()
                    os.fsync(output.fileno())
                metadata = inspect_package(temporary, kind)
                allowed = config.get("apt", {}).get("architectures", [])
                if kind == "apt" and metadata["architecture"] not in allowed + ["all"]:
                    raise ValueError("Architecture not configured")
                digest = hasher.hexdigest()
                target = root / (digest + "." + extension)
                if target.is_symlink():
                    raise ValueError("Unsafe staging path")
                # Same digest is idempotent. Never overwrite an existing file.
                try:
                    os.link(temporary, target)
                except FileExistsError:
                    if hashlib.sha256(target.read_bytes()).hexdigest() != digest:
                        raise ValueError("Staged artifact checksum conflict")
                self.reply(201, {**metadata, "sha256": digest, "size": length})
            except (ValueError, OSError, subprocess.SubprocessError):
                self.reply(422, {"detail": "Package rejected or staging unavailable"})
            finally:
                try:
                    if temporary:
                        temporary.unlink(missing_ok=True)
                finally:
                    uploads.release()

    server = ThreadingHTTPServer(("0.0.0.0", 8083), Handler)
    server.daemon_threads = True
    server.serve_forever()


def copy_tree(source, destination):
    if source.is_symlink():
        raise ValueError("Unexpected generation symlink")
    for folder, dirs, files in os.walk(source, followlinks=False):
        current = Path(folder)
        relative = current.relative_to(source)
        (destination / relative).mkdir(parents=True, exist_ok=True)
        if any((current / name).is_symlink() for name in dirs + files):
            raise ValueError("Symlinks are not allowed in published generations")
        for name in files:
            os.link(current / name, destination / relative / name)


def keyring(signing, home, expected=None):
    environment = {**os.environ, "GNUPGHOME": str(home), "HOME": "/tmp"}
    home.mkdir(mode=0o700, exist_ok=True)
    command(["gpg", "--batch", "--import", signing / "private.key"], env=environment)
    records = (
        command(
            ["gpg", "--batch", "--with-colons", "--list-secret-keys"], env=environment
        )
        .decode()
        .splitlines()
    )
    fingerprints = [line.split(":")[9] for line in records if line.startswith("fpr:")]
    if not fingerprints or not re.fullmatch(r"[A-F0-9]{40,64}", fingerprints[0]):
        raise ValueError("Signing key unavailable")
    selected = expected.upper() if expected else fingerprints[0]
    if selected not in fingerprints:
        raise ValueError("Configured signing key fingerprint is not available")
    return environment, selected


def sign(path, environment, fingerprint, signing, *, clear=False):
    args = [
        "gpg",
        "--batch",
        "--yes",
        "--pinentry-mode",
        "loopback",
        "--local-user",
        fingerprint,
    ]
    if (signing / "passphrase").exists():
        args += ["--passphrase-file", signing / "passphrase"]
    output = path.parent / ("InRelease" if clear else path.name + ".gpg")
    if path.name == "repomd.xml":
        output = path.with_suffix(".xml.asc")
    args += [
        "--armor",
        "--output",
        output,
        "--clearsign" if clear else "--detach-sign",
        path,
    ]
    command(args, env=environment)
    return output


def apt_metadata(config, generation, active, environment, fingerprint, signing):
    apt = config["apt"]
    suite = apt["suites"][0]
    component = apt["components"][0]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", suite) or not re.fullmatch(
        r"[A-Za-z0-9_-]+", component
    ):
        raise ValueError("Invalid suite/component")
    # Index only active files in one process; retained files stay out of Packages.
    # These are links to the locked, unpublished generation, never to a live mirror.
    with tempfile.TemporaryDirectory(
        prefix=".apt-index-", dir=generation.parent
    ) as tmp:
        selected = Path(tmp)
        for relative in active:
            destination = selected / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.link(generation / relative, destination)
        all_data = command(["apt-ftparchive", "packages", "."], cwd=selected).decode()
    all_data = "\n".join(
        line.replace("Filename: ./", "Filename: ", 1)
        if line.startswith("Filename: ./")
        else line
        for line in all_data.splitlines()
    )
    for arch in dict.fromkeys(apt["architectures"] + ["all"]):
        folder = generation / "dists" / suite / component / ("binary-" + arch)
        folder.mkdir(parents=True, exist_ok=True)
        blocks = [
            block
            for block in all_data.split("\n\n")
            if block.strip()
            and any(
                line == "Architecture: " + allowed
                for allowed in ([arch, "all"] if arch != "all" else ["all"])
                for line in block.splitlines()
            )
        ]
        data = ("\n\n".join(blocks) + "\n\n" if blocks else "").encode()
        (folder / "Packages").write_bytes(data)
        (folder / "Packages.gz").write_bytes(gzip.compress(data, mtime=0))
        for name in ("Packages", "Packages.gz"):
            value = (folder / name).read_bytes()
            digest = hashlib.sha256(value).hexdigest()
            hashed = folder / "by-hash/SHA256" / digest
            hashed.parent.mkdir(parents=True, exist_ok=True)
            if not hashed.exists():
                os.link(folder / name, hashed)
    base = generation / "dists" / suite
    flags = [
        "-o",
        "APT::FTPArchive::Release::Suite=" + suite,
        "-o",
        "APT::FTPArchive::Release::Codename=" + suite,
        "-o",
        "APT::FTPArchive::Release::Components=" + component,
        "-o",
        "APT::FTPArchive::Release::Architectures="
        + " ".join(apt["architectures"] + ["all"]),
        "-o",
        "APT::FTPArchive::Release::Acquire-By-Hash=yes",
    ]
    (base / "Release").write_bytes(
        command(["apt-ftparchive", *flags, "release", "dists/" + suite], cwd=generation)
    )
    sign(base / "Release", environment, fingerprint, signing)
    sign(base / "Release", environment, fingerprint, signing, clear=True)
    public = generation / "archive-key.asc"
    public.write_bytes(
        command(["gpg", "--batch", "--armor", "--export", fingerprint], env=environment)
    )
    command(
        [
            "gpgv",
            "--keyring",
            environment["GNUPGHOME"] + "/pubring.kbx",
            base / "InRelease",
        ]
    )


def rpm_metadata(config, generation, active, environment, fingerprint, signing):
    trust = Path(environment["GNUPGHOME"]) / "rpmdb"
    trust.mkdir()
    public = generation / "archive-key.asc"
    public.write_bytes(
        command(["gpg", "--batch", "--armor", "--export", fingerprint], env=environment)
    )
    command(["rpmkeys", "--dbpath", trust, "--import", public])
    if config.get("rpm", {}).get("signingKeys"):
        extra = trust.parent / "extra-public-keys.asc"
        extra.write_text(config["rpm"]["signingKeys"])
        command(["rpmkeys", "--dbpath", trust, "--import", extra])
    for relative in active:
        result = command(
            ["rpmkeys", "--dbpath", trust, "--checksig", generation / relative]
        ).decode()
        if "signatures OK" not in result:
            raise ValueError("RPM must carry a trusted package signature")
    # Exclude retained-but-unreferenced RPMs from generated metadata.
    with tempfile.NamedTemporaryFile(mode="w", dir="/tmp") as listing:
        listing.write("\n".join(active) + "\n")
        listing.flush()
        command(["createrepo_c", "--pkglist", listing.name, generation])
    signed = sign(generation / "repodata/repomd.xml", environment, fingerprint, signing)
    command(
        [
            "gpgv",
            "--keyring",
            environment["GNUPGHOME"] + "/pubring.kbx",
            signed,
            generation / "repodata/repomd.xml",
        ]
    )


def age_plan(paths, references, state, kind, days, enabled):
    import package_retention

    previous = package_retention.read_state(state, kind)
    pending = {}
    expired = []
    timestamp = time.time()
    for name, path in paths.items():
        if name in references:
            continue
        identity = package_retention.fingerprint(path)
        old = previous.get(name)
        record = (
            old
            if old and old["fingerprint"] == identity
            else {"since": timestamp, "fingerprint": identity}
        )
        if not enabled or timestamp - record["since"] >= days * 86400:
            expired.append((path, identity))
        else:
            pending[name] = record
    return pending, expired


def publish(config, manifest, root=Path("/mirror"), signing=Path("/signing")):
    if config["type"] not in ("apt", "rpm"):
        raise ValueError("Unsupported hosted repository format")
    if config.get("mode") != "hosted" or not config.get("publishing", {}).get(
        "enabled"
    ):
        raise ValueError("Not an enabled hosted repository")
    identifier = str(uuid.UUID(manifest["generation"]))
    hashes = manifest["artifacts"]
    known = manifest.get("known", hashes)
    if any(not HEX.fullmatch(value) for value in known):
        raise ValueError("Invalid known-artifact list")
    if (
        len(hashes) > 10000
        or len(set(hashes)) != len(hashes)
        or any(not HEX.fullmatch(value) for value in hashes)
    ):
        raise ValueError("Invalid publication manifest")
    root = root.resolve()
    generations = root / ".generations"
    generations.mkdir(exist_ok=True)
    if generations.is_symlink() or (root / ".incoming").is_symlink():
        raise ValueError("Unsafe repository directories")
    restore = None
    if manifest.get("restore_generation"):
        restore = generations / str(uuid.UUID(manifest["restore_generation"]))
        if restore.is_symlink() or not restore.is_dir():
            raise ValueError("Restore generation is no longer retained")
        previous = json.loads((restore / "publication.json").read_text())
        if set(previous["artifacts"]) != set(hashes):
            raise ValueError("Restore manifest does not match retained generation")
    current = root / "repository"
    if current.is_symlink():
        existing = current.resolve(strict=True)
        if existing.parent != generations:
            raise ValueError("Publication link escapes generation directory")
        if (existing / "publication.json").exists() and json.loads(
            (existing / "publication.json").read_text()
        )["generation"] == identifier:
            prior = json.loads((existing / "publication.json").read_text())
            if set(prior["artifacts"]) != set(hashes):
                raise ValueError(
                    "Generation identity conflicts with publication manifest"
                )
            return  # Restart after successful promotion is idempotent.
    elif current.exists():
        if not current.is_dir() or any(current.iterdir()):
            raise ValueError(
                "Existing mirror content requires explicit hosted migration"
            )
        existing = None
    else:
        existing = None
    with (
        tempfile.TemporaryDirectory(dir=generations, prefix=".build-") as temporary,
        tempfile.TemporaryDirectory(prefix="publisher-") as home,
    ):
        generation = Path(temporary)
        environment, fingerprint = keyring(
            signing,
            Path(home) / "gnupg",
            config.get("publishing", {}).get("signingFingerprint"),
        )
        extension = "deb" if config["type"] == "apt" else "rpm"
        active = []
        # Retained pool URLs and by-hash indexes survive across promotion.
        if existing and (existing / "pool").exists():
            copy_tree(existing / "pool", generation / "pool")
        if existing and config["type"] == "apt":
            for hashed in (existing / "dists").rglob("by-hash"):
                copy_tree(hashed, generation / hashed.relative_to(existing))
        for digest in hashes:
            source = root / ".incoming" / (digest + "." + extension)
            relative = "pool/" + digest[:2] + "/" + digest + "." + extension
            destination = generation / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            if destination.exists():
                source = destination
            elif not source.exists() and restore:
                source = restore / relative
            if source.is_symlink() or not source.is_file():
                raise ValueError("Publication artifact missing")
            hasher = hashlib.sha256()
            with source.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1048576), b""):
                    hasher.update(chunk)
            if hasher.hexdigest() != digest:
                raise ValueError("Artifact checksum mismatch")
            if source != destination:
                os.link(source, destination)
            active.append(relative)
        if config["type"] == "apt":
            apt_metadata(config, generation, active, environment, fingerprint, signing)
        else:
            rpm_metadata(config, generation, active, environment, fingerprint, signing)
        import package_retention

        package_retention.current_references(config, generation)
        state = root / ".hosted-retention.json"
        candidate_state = Path(home) / "retention.json"
        if state.is_symlink():
            raise ValueError("Unsafe retention state")
        if state.exists():
            shutil.copyfile(state, candidate_state)
        if config.get("retention", {}).get("enabled"):
            package_retention.cleanup(config, generation, state_path=candidate_state)
        else:
            for relative, _identity in package_retention.candidates(
                generation, config["type"]
            ):
                if relative not in active:
                    (generation / relative).unlink()
        policy = config.get("retention", {})
        days = policy.get("days", 7)
        enabled = policy.get("enabled", False)
        index_paths = (
            {
                path.relative_to(generation).as_posix(): path
                for path in (generation / "dists").rglob("by-hash/SHA256/*")
            }
            if config["type"] == "apt"
            else {}
        )
        current_indexes = set()
        for package_index in (
            (generation / "dists").rglob("Packages*") if config["type"] == "apt" else []
        ):
            if package_index.is_file() and package_index.name in (
                "Packages",
                "Packages.gz",
            ):
                digest = hashlib.sha256(package_index.read_bytes()).hexdigest()
                current_indexes.add(
                    (package_index.parent / "by-hash/SHA256" / digest)
                    .relative_to(generation)
                    .as_posix()
                )
        index_state = root / ".hosted-index-retention.json"
        index_pending, index_expired = age_plan(
            index_paths, current_indexes, index_state, config["type"], days, enabled
        )
        for path, identity in index_expired:
            if package_retention.fingerprint(path) == identity:
                path.unlink()
        stage_state = root / ".hosted-staging-retention.json"
        previous_stage = package_retention.read_state(stage_state, config["type"])
        remembered = {digest for digest in previous_stage if HEX.fullmatch(digest)}
        stage_paths = {
            digest: root / ".incoming" / (digest + "." + extension)
            for digest in set(known) | remembered
            if (root / ".incoming" / (digest + "." + extension)).exists()
        }
        stage_pending, stage_expired = age_plan(
            stage_paths, set(hashes), stage_state, config["type"], days, enabled
        )
        (generation / "publication.json").write_text(
            json.dumps(
                {
                    "generation": identifier,
                    "artifacts": hashes,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
            )
        )
        final = generations / identifier
        if final.exists():
            # Unpromoted generation from a crash is verified by rebuilding.
            if final.is_symlink():
                raise ValueError("Unsafe generation path")
            shutil.rmtree(final)
        os.rename(generation, final)
        link = root / (".publication-" + identifier)
        link.unlink(missing_ok=True)
        link.symlink_to(".generations/" + identifier, target_is_directory=True)
        if current.exists() and not current.is_symlink():
            current.rmdir()
        os.replace(link, current)
        print(
            "REPOKILN_EVENT "
            + json.dumps(
                {
                    "version": 1,
                    "stage": "publication",
                    "status": "promoted",
                    "generation": identifier,
                }
            ),
            flush=True,
        )
        if candidate_state.exists():
            with (
                candidate_state.open("rb") as source,
                tempfile.NamedTemporaryFile(
                    dir=root, prefix=".state-", delete=False
                ) as out,
            ):
                out.write(source.read())
                out.flush()
                os.fsync(out.fileno())
                temp_state = Path(out.name)
            os.replace(temp_state, state)
        package_retention.write_state(index_state, config["type"], index_pending)
        for path, identity in stage_expired:
            if path.is_symlink():
                raise ValueError("Unsafe staged artifact")
            if path.exists() and package_retention.fingerprint(path) == identity:
                path.unlink()
        package_retention.write_state(stage_state, config["type"], stage_pending)
        descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        # Old generations preserve in-flight opens and permit bounded rollback.
        days = max(1, config.get("retention", {}).get("days", 7))
        for old in generations.iterdir():
            if (
                old == final
                or old.is_symlink()
                or not old.is_dir()
                or old.name.startswith(".")
            ):
                continue
            if time.time() - old.stat().st_mtime > days * 86400:
                shutil.rmtree(old)
        print(
            "REPOKILN_EVENT "
            + json.dumps(
                {
                    "version": 1,
                    "stage": "publication",
                    "status": "succeeded",
                    "generation": identifier,
                }
            ),
            flush=True,
        )


def main():
    config = json.loads(Path("/config/repository.json").read_text())
    with open("/mirror/.repo-sync.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit(75) from None
        manifest = json.loads(Path("/publication/manifest.json").read_text())
        publish(config, manifest)
