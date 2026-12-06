"""Pacman mirrors: authenticated packages, bounded metadata, staged publication."""

import base64
import hashlib
import os
import re
import subprocess
import tarfile
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit

import apk_repository
import package_retention

DEFAULT_KEYS = Path("/usr/share/repokiln/archlinux-keyring")
INDEX_LIMIT = 128 * 1024**2
SIGNATURE_LIMIT = 64 * 1024
PACKAGE_LIMIT = 32 * 1024**3
EXPANDED_LIMIT = 64 * 1024**3


def settings(config):
    if config.get("mode") == "hosted" or config.get("publishing", {}).get("enabled"):
        raise ValueError("Pacman hosted publishing is not supported")
    value = config["pacman"]
    for field in ("repositories", "architectures"):
        items = value.get(field)
        if (
            not isinstance(items, list)
            or not items
            or not all(
                isinstance(x, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", x)
                for x in items
            )
            or len(set(items)) != len(items)
        ):
            raise ValueError("Invalid Pacman " + field)
    for field in ("includeFiles", "requireDatabaseSignature"):
        if field in value and not isinstance(value[field], bool):
            raise ValueError("Invalid Pacman " + field)
    if config.get("mode", "mirror") != "replica":
        url = urlsplit(value.get("baseurl", ""))
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.query
            or url.fragment
        ):
            raise ValueError("Pacman upstream must be HTTPS without URL credentials")
    return value


def command(home, args, **kwargs):
    return subprocess.run(
        [
            "gpg",
            "--batch",
            "--no-auto-key-retrieve",
            "--auto-key-locate",
            "clear",
            "--homedir",
            str(home),
            *map(str, args),
        ],
        check=True,
        capture_output=True,
        timeout=300,
        **kwargs,
    )


@contextmanager
def keys(config):
    custom = settings(config).get("signingKeys", "")
    if not isinstance(custom, str) or "PRIVATE KEY" in custom:
        raise ValueError("Pacman signingKeys must contain public keys")
    with tempfile.TemporaryDirectory(prefix="pacman-keys-") as tmp:
        home = Path(tmp)
        revoked = set()
        if custom:
            command(home, ["--import"], input=custom.encode())
        else:
            command(home, ["--import", DEFAULT_KEYS / "archlinux.gpg"])
            for line in (DEFAULT_KEYS / "archlinux-revoked").read_text().splitlines():
                line = line.split("#", 1)[0].strip().upper()
                if line:
                    if not re.fullmatch(r"[A-F0-9]{40,64}", line):
                        raise ValueError("Invalid distribution revocation list")
                    revoked.add(line)
        # Trust the explicitly supplied distribution/custom key set. Never fetch keys.
        # GPG status checks below reject expired/revoked keys as well as bad signatures.
        yield home, revoked


def signature(trust, sig, path):
    home, revoked = trust
    if (
        sig.is_symlink()
        or not sig.is_file()
        or not 0 < sig.stat().st_size <= SIGNATURE_LIMIT
    ):
        raise ValueError("Invalid Pacman signature file")
    output = command(home, ["--status-fd", "1", "--verify", sig, path]).stdout.decode()
    statuses = [
        line.split()[1:] for line in output.splitlines() if line.startswith("[GNUPG:] ")
    ]
    invalid = {
        "BADSIG",
        "ERRSIG",
        "REVKEYSIG",
        "EXPKEYSIG",
        "EXPSIG",
        "KEYEXPIRED",
        "SIGEXPIRED",
        "NO_PUBKEY",
    }
    valid = [s for s in statuses if s and s[0] == "VALIDSIG"]
    if (
        any(s and s[0] in invalid for s in statuses)
        or not valid
        or any(s[1].upper() in revoked or s[-1].upper() in revoked for s in valid)
    ):
        raise ValueError("Untrusted, expired or revoked Pacman signature")


class LimitedInfo(tarfile.TarInfo):
    expanded_limit = EXPANDED_LIMIT

    def _proc_member(self, archive):
        if archive.fileobj.tell() > self.expanded_limit:
            raise ValueError("Pacman archive exceeds expanded size limit")
        return super()._proc_member(archive)

    @classmethod
    def frombuf(cls, buf, encoding, errors):
        info = super().frombuf(buf, encoding, errors)
        # Check extension headers before tarfile reads their contents into memory.
        if (
            info.size < 0
            or info.size > EXPANDED_LIMIT
            or (info.type in (b"x", b"g", b"L", b"K") and info.size > 1024**2)
        ):
            raise ValueError("Oversized Pacman archive member")
        return info


@contextmanager
def archive(path, limit=EXPANDED_LIMIT):
    class ScopedInfo(LimitedInfo):
        expanded_limit = limit

    try:
        with path.open("rb") as raw:
            if raw.peek(4)[:4] == b"\x28\xb5\x2f\xfd":
                import zstandard

                with (
                    zstandard.ZstdDecompressor().stream_reader(raw) as stream,
                    tarfile.open(fileobj=stream, mode="r|", tarinfo=ScopedInfo) as tar,
                ):
                    yield tar
            else:
                with tarfile.open(fileobj=raw, mode="r|*", tarinfo=ScopedInfo) as tar:
                    yield tar
    except (tarfile.TarError, EOFError) as error:
        raise ValueError("Invalid Pacman archive") from error


def records(path, arch):
    if path.is_symlink() or not path.is_file() or path.stat().st_size > INDEX_LIMIT:
        raise ValueError("Unsafe Pacman database")
    result = {}
    names = set()
    expanded = 0
    with archive(path, limit=1024**3) as tar:
        for number, member in enumerate(tar):
            expanded += member.size
            parts = Path(member.name).parts
            if (
                number > 300000
                or expanded > 1024**3
                or member.size > 16 * 1024**2
                or member.issym()
                or member.islnk()
                or Path(member.name).is_absolute()
                or ".." in parts
            ):
                raise ValueError("Unsafe Pacman metadata archive")
            if member.isdir():
                continue
            if not member.isfile() or len(parts) != 2:
                raise ValueError("Invalid Pacman metadata entry")
            if parts[-1] != "desc":
                continue
            if member.size > 1024**2:
                raise ValueError("Pacman descriptor too large")
            text = tar.extractfile(member).read().decode()
            fields = {}
            current = None
            for line in text.splitlines():
                if re.fullmatch(r"%[A-Z0-9_]+%", line):
                    current = line[1:-1]
                    if current in fields:
                        raise ValueError("Duplicate Pacman metadata field")
                    fields[current] = []
                elif line:
                    if current is None:
                        raise ValueError("Invalid Pacman descriptor")
                    fields[current].append(line)

            def one(key, fields=fields):
                values = fields.get(key, [])
                if len(values) != 1:
                    raise ValueError("Invalid Pacman " + key)
                return values[0]

            filename = one("FILENAME")
            name, version, architecture = one("NAME"), one("VERSION"), one("ARCH")
            if (
                not package_retention.is_pacman_package(filename)
                or filename.endswith(".sig")
                or len(filename) > 255
            ):
                raise ValueError("Unsafe Pacman package filename")
            if (
                not re.fullmatch(r"[A-Za-z0-9@][A-Za-z0-9@._+:-]*", name)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+~:=-]*", version)
                or architecture not in (arch, "any")
            ):
                raise ValueError("Invalid Pacman package identity/architecture")
            size = int(one("CSIZE"))
            digest = one("SHA256SUM").lower()
            if not 0 < size <= PACKAGE_LIMIT or not re.fullmatch(
                r"[a-f0-9]{64}", digest
            ):
                raise ValueError("Invalid Pacman package size/checksum")
            embedded = (
                base64.b64decode(one("PGPSIG"), validate=True)
                if "PGPSIG" in fields
                else None
            )
            if embedded is not None and not 0 < len(embedded) <= SIGNATURE_LIMIT:
                raise ValueError("Invalid embedded Pacman signature")
            if filename in result or name in names:
                raise ValueError("Duplicate Pacman package")
            names.add(name)
            result[filename] = {
                "name": name,
                "version": version,
                "arch": architecture,
                "size": size,
                "sha256": digest,
                "signature": embedded,
            }
            tar.members.clear()
    return result


def digest(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024**2), b""):
            result.update(chunk)
    return result.hexdigest()


def package_identity(path, entry):
    found = None
    total = 0
    with archive(path) as tar:
        for number, member in enumerate(tar):
            total += member.size
            if number > 500000 or total > EXPANDED_LIMIT:
                raise ValueError("Pacman package archive too large")
            if member.name in (".PKGINFO", "./.PKGINFO"):
                if found is not None or not member.isfile() or member.size > 1024**2:
                    raise ValueError("Invalid Pacman package metadata")
                found = {}
                for line in tar.extractfile(member).read().decode().splitlines():
                    if " = " in line:
                        key, value = line.split(" = ", 1)
                        if key in ("pkgname", "pkgver", "arch"):
                            if key in found:
                                raise ValueError("Duplicate package identity field")
                            found[key] = value
            tar.members.clear()
    if found != {
        "pkgname": entry["name"],
        "pkgver": entry["version"],
        "arch": entry["arch"],
    }:
        raise ValueError("Pacman package identity differs from database")


def cells(config):
    value = settings(config)
    for repo in value["repositories"]:
        for arch in value["architectures"]:
            yield repo, arch, Path(repo) / "os" / arch


def metadata(config, root, repo, arch, relative, trust=None):
    base = package_retention.package_file(root, (relative / (repo + ".db")).as_posix())
    entries = records(base, arch)
    indexes = [base]
    if settings(config).get("includeFiles", True):
        files = package_retention.package_file(
            root, (relative / (repo + ".files")).as_posix()
        )
        other = records(files, arch)
        identity = lambda items: {
            name: {k: v for k, v in data.items() if k != "signature"}
            for name, data in items.items()
        }
        if identity(entries) != identity(other):
            raise ValueError("Pacman database and file database disagree")
        indexes.append(files)
    for index in indexes:
        sig = index.with_name(index.name + ".sig")
        if sig.is_symlink():
            raise ValueError("Unsafe database signature")
        if sig.exists():
            if trust is not None:
                signature(trust, sig, index)
        elif settings(config).get("requireDatabaseSignature", False):
            raise ValueError("Required Pacman database signature missing")
    return entries


def referenced(config, root):
    result = set()
    for repo, arch, relative in cells(config):
        for name in metadata(config, root, repo, arch, relative):
            result.update(
                ((relative / name).as_posix(), (relative / (name + ".sig")).as_posix())
            )
    return result


def validate(config, root):
    count = 0
    with keys(config) as trust:
        for repo, arch, relative in cells(config):
            for name, entry in metadata(
                config, root, repo, arch, relative, trust
            ).items():
                path = package_retention.package_file(
                    root, (relative / name).as_posix()
                )
                sig = package_retention.package_file(
                    root, (relative / (name + ".sig")).as_posix()
                )
                if (
                    not path.is_file()
                    or path.stat().st_size != entry["size"]
                    or digest(path) != entry["sha256"]
                ):
                    raise ValueError("Pacman package checksum mismatch")
                signature(trust, sig, path)
                if (
                    entry["signature"] is not None
                    and sig.read_bytes() != entry["signature"]
                ):
                    raise ValueError("Embedded/detached package signature mismatch")
                package_identity(path, entry)
                count += 1
    return count


def optional_signature(url, path, required):
    try:
        apk_repository.download(url, path, SIGNATURE_LIMIT)
    except HTTPError as error:
        if error.code != 404 or required:
            raise
        return False
    return True


def sync(config, target, event):
    value = settings(config)
    promotions = []
    indexes = []
    remove = []
    with (
        keys(config) as trust,
        tempfile.TemporaryDirectory(prefix=".pacman-", dir=target.parent) as tmp,
    ):
        stage = Path(tmp)
        for repo, arch, relative in cells(config):
            staged = stage / relative
            staged.mkdir(parents=True)
            upstream = value["baseurl"].rstrip("/") + "/" + relative.as_posix() + "/"
            if not value.get("includeFiles", True):
                remove.extend(
                    package_retention.package_file(
                        target, (relative / (repo + suffix)).as_posix()
                    )
                    for suffix in (".files", ".files.sig")
                )
            for suffix in (
                [".db", ".files"] if value.get("includeFiles", True) else [".db"]
            ):
                name = repo + suffix
                destination = package_retention.package_file(
                    target, (relative / name).as_posix()
                )
                event("metadata")
                apk_repository.download(upstream + name, staged / name, INDEX_LIMIT)
                sig = staged / (name + ".sig")
                if optional_signature(
                    upstream + name + ".sig",
                    sig,
                    value.get("requireDatabaseSignature", False),
                ):
                    signature(trust, sig, staged / name)
                    indexes.append((sig, destination.with_name(name + ".sig")))
                else:
                    remove.append(destination.with_name(name + ".sig"))
                indexes.append((staged / name, destination))
            entries = metadata(config, stage, repo, arch, relative, trust)
            for number, (name, entry) in enumerate(entries.items(), 1):
                destination = package_retention.package_file(
                    target, (relative / name).as_posix()
                )
                candidate = destination
                if (
                    not destination.is_file()
                    or destination.stat().st_size != entry["size"]
                    or digest(destination) != entry["sha256"]
                ):
                    candidate = staged / name
                    apk_repository.download(
                        upstream + quote(name, safe=""),
                        candidate,
                        PACKAGE_LIMIT,
                        entry["size"],
                    )
                    if digest(candidate) != entry["sha256"]:
                        raise ValueError("Pacman upstream package checksum mismatch")
                    promotions.append((candidate, destination))
                sig = staged / (name + ".sig")
                if entry["signature"] is not None:
                    sig.write_bytes(entry["signature"])
                else:
                    apk_repository.download(
                        upstream + quote(name + ".sig", safe=""), sig, SIGNATURE_LIMIT
                    )
                signature(trust, sig, candidate)
                package_identity(candidate, entry)
                promotions.append((sig, destination.with_name(name + ".sig")))
                if number % 100 == 0 or number == len(entries):
                    event(
                        "verification",
                        packages_processed=number,
                        packages_total=len(entries),
                    )
        # All cells validate before any new packages/indexes replace published files.
        for source, destination in promotions + indexes:
            destination.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, destination)
        for path in remove:
            path.unlink(missing_ok=True)
