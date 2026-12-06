"""Reference-based package retention; callers must hold the mirror write lock."""

import bz2
from contextlib import contextmanager
import gzip
import hashlib
import io
import json
import lzma
import math
import os
import re
from pathlib import Path, PurePosixPath
import stat
import tempfile
import time
from urllib.parse import unquote, urlsplit
import xml.etree.ElementTree as ET


def is_pacman_package(name):
    return bool(
        re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.+@~:-]*\.pkg\.tar(?:\.(?:zst|xz|gz|bz2))?(?:\.sig)?",
            name,
        )
    )


class RetentionError(RuntimeError):
    pass


def policy(config):
    settings = config.get("retention", {})
    if not isinstance(settings, dict) or not isinstance(
        settings.get("enabled", False), bool
    ):
        raise RetentionError("retention.enabled must be a boolean")
    days = settings.get("days", 7)
    if isinstance(days, bool) or not isinstance(days, int) or days < 1:
        raise RetentionError("retention.days must be a positive integer")
    return settings.get("enabled", False), days


def relative_path(value, *, encoded=False):
    if not isinstance(value, str) or not value or "\\" in value or "\x00" in value:
        raise RetentionError("Invalid package/index path")
    if encoded:
        if (
            urlsplit(value).scheme
            or urlsplit(value).netloc
            or "?" in value
            or "#" in value
        ):
            raise RetentionError("Package/index locations must be relative paths")
        value = unquote(value)
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or ".." in path.parts
        or not path.parts
        or path == PurePosixPath(".")
    ):
        raise RetentionError("Package/index path escapes the mirror")
    return path.as_posix()


def metadata_file(root, value):
    path = root / relative_path(value, encoded=True)
    resolved = path.resolve(strict=True)
    if not resolved.is_relative_to(root.resolve()) or not resolved.is_file():
        raise RetentionError("Index path escapes the mirror or is not a file")
    return path


def package_file(root, value):
    path = root
    for part in PurePosixPath(relative_path(value)).parts:
        path = path / part
        if path.is_symlink():
            raise RetentionError("Package path contains a symlink; cleanup refused")
    return path


@contextmanager
def index_stream(path):
    suffix = path.suffix
    opener = {".gz": gzip.open, ".xz": lzma.open, ".bz2": bz2.open}.get(suffix)
    if suffix == ".zst":
        try:
            import zstandard
        except ImportError:
            raise RetentionError(
                "Zstandard support is required to read this index"
            ) from None
        with path.open("rb") as source:
            with zstandard.ZstdDecompressor().stream_reader(source) as stream:
                yield io.BufferedReader(stream)
    elif opener:
        with opener(path, "rb") as stream:
            yield stream
    else:
        with path.open("rb") as stream:
            yield stream


def paragraphs(path):
    with index_stream(path) as stream:
        fields = {}
        current = None
        for raw in stream:
            line = raw.decode("utf-8").rstrip("\r\n")
            if not line:
                if fields:
                    yield fields
                fields, current = {}, None
            elif line[0].isspace():
                if current is None:
                    raise RetentionError("Malformed Debian index continuation")
                fields[current] += "\n" + line.strip()
            else:
                key, separator, value = line.partition(":")
                if not separator or key in fields:
                    raise RetentionError("Malformed or duplicate Debian index field")
                fields[key], current = value.strip(), key
        if fields:
            yield fields


def verify_index(path, algorithm, digest, size=None):
    if algorithm not in ("sha256", "sha512"):
        raise RetentionError("Unsupported index checksum algorithm")
    hasher = hashlib.new(algorithm)
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    if hasher.hexdigest() != digest or (
        size is not None and path.stat().st_size != int(size)
    ):
        raise RetentionError("Index checksum/size mismatch; cleanup refused")


def apt_references(config, root):
    apt = config["apt"]
    if not all(apt.get(key) for key in ("suites", "components", "architectures")):
        raise RetentionError("APT suites, components and architectures are required")
    referenced = set()
    for suite in apt["suites"]:
        base = "dists/" + relative_path(suite)
        release = list(paragraphs(metadata_file(root, base + "/Release")))
        if len(release) != 1 or "SHA256" not in release[0]:
            raise RetentionError("Missing authoritative Release SHA256 index list")
        checksums = {}
        for line in release[0]["SHA256"].splitlines():
            if not line.strip():
                continue
            checksum, size, name = line.split()
            name = relative_path(name)
            if name in checksums:
                raise RetentionError("Duplicate Release index checksum")
            checksums[name] = (checksum, int(size))
        indexes = []
        for component in apt["components"]:
            for arch in dict.fromkeys([*apt["architectures"], "all"]):
                indexes.append(
                    (
                        component + "/binary-" + arch + "/Packages",
                        False,
                        arch == "all" and arch not in apt["architectures"],
                    )
                )
            if apt.get("source", False):
                indexes.append((component + "/source/Sources", True, False))
        for index, source, optional in indexes:
            advertised = [
                (index + suffix, checksums[index + suffix])
                for suffix in (".xz", ".gz", ".bz2", ".zst", "")
                if index + suffix in checksums
            ]
            if optional and not advertised:
                continue
            if not advertised:
                raise RetentionError("Required index is absent from Release: " + index)
            selected = next(
                (
                    (name, info)
                    for name, info in advertised
                    if (root / base / name).exists()
                ),
                None,
            )
            if selected is None:
                raise RetentionError("Required local index is missing: " + index)
            name, (digest, size) = selected
            path = metadata_file(root, base + "/" + name)
            verify_index(path, "sha256", digest, size)
            for fields in paragraphs(path):
                if source:
                    directory = relative_path(fields["Directory"], encoded=True)
                    files = fields.get("Checksums-Sha256") or fields.get("Files")
                    if not files:
                        raise RetentionError("Source index has no source file list")
                    for line in files.splitlines():
                        if line.strip():
                            _checksum, _size, filename = line.split()
                            referenced.add(
                                relative_path(directory + "/" + filename, encoded=True)
                            )
                else:
                    referenced.add(relative_path(fields["Filename"], encoded=True))
    return referenced


def rpm_references(root):
    document = ET.parse(metadata_file(root, "repodata/repomd.xml"))
    ns = {"r": "http://linux.duke.edu/metadata/repo"}
    entries = document.findall("r:data[@type='primary']", ns)
    if len(entries) != 1:
        raise RetentionError("Exactly one RPM primary index is required")
    entry = entries[0]
    checksum, location = entry.find("r:checksum", ns), entry.find("r:location", ns)
    if checksum is None or location is None:
        raise RetentionError("Missing RPM primary checksum/location")
    path = metadata_file(root, location.attrib["href"])
    size = entry.find("r:size", ns)
    verify_index(
        path,
        checksum.attrib["type"],
        checksum.text,
        size.text if size is not None else None,
    )
    referenced = set()
    with index_stream(path) as stream:
        count, expected = 0, None
        for event, element in ET.iterparse(stream, events=("start", "end")):
            if (
                event == "start"
                and element.tag == "{http://linux.duke.edu/metadata/common}metadata"
            ):
                expected = int(element.attrib["packages"])
            if (
                event == "end"
                and element.tag == "{http://linux.duke.edu/metadata/common}package"
            ):
                location = element.find(
                    "{http://linux.duke.edu/metadata/common}location"
                )
                if location is None:
                    raise RetentionError("RPM package has no location")
                referenced.add(relative_path(location.attrib["href"], encoded=True))
                count += 1
                element.clear()
        if expected is None or expected != count:
            raise RetentionError("Incomplete RPM primary package list")
    return referenced


def current_references(config, root):
    try:
        if config["type"] == "pacman":
            import pacman_repository

            references = pacman_repository.referenced(config, root)
        elif config["type"] == "apk":
            import apk_repository

            references = apk_repository.referenced(config, root)
        elif config["type"] in ("apt", "rpm"):
            references = (
                apt_references(config, root)
                if config["type"] == "apt"
                else rpm_references(root)
            )
        else:
            raise RetentionError("Unsupported repository format")
        for name in references:
            if not package_file(root, name).is_file():
                raise RetentionError("A referenced package is missing; cleanup refused")
        return references
    except (ET.ParseError, UnicodeError, EOFError, KeyError, ValueError) as error:
        raise RetentionError(
            "Invalid repository metadata; cleanup refused: " + str(error)
        ) from error


def fingerprint(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise RetentionError("Cleanup candidate is not a regular file")
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def candidates(root, kind):
    # Never walk metadata, temporary sync state or symlinked directories.
    for directory, dirs, files in os.walk(
        root, followlinks=False, onerror=lambda e: (_ for _ in ()).throw(e)
    ):
        dirs[:] = [
            name
            for name in dirs
            if not name.startswith(".")
            and name not in ("dists", "repodata")
            and not (Path(directory) / name).is_symlink()
        ]
        for name in files:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            relative = path.relative_to(root).as_posix()
            apt_package = relative.startswith("pool/") or name.endswith(
                (
                    ".deb",
                    ".udeb",
                    ".dsc",
                    ".tar.gz",
                    ".tar.xz",
                    ".tar.bz2",
                    ".tar.zst",
                    ".diff.gz",
                )
            )
            if (
                (kind == "apt" and apt_package)
                or (kind == "rpm" and name.endswith(".rpm"))
                or (kind == "apk" and name.endswith(".apk"))
                or (kind == "pacman" and is_pacman_package(name))
            ):
                yield relative, fingerprint(path)


def read_state(path, kind):
    if path.is_symlink():
        raise RetentionError("Retention state must not be a symlink")
    if not path.exists():
        return {}
    state = json.loads(path.read_text())
    if (
        not isinstance(state, dict)
        or state.get("version") != 1
        or state.get("kind") != kind
        or not isinstance(state.get("pending"), dict)
    ):
        raise RetentionError("Invalid retention state; cleanup refused")
    for name, record in state["pending"].items():
        relative_path(name)
        if not isinstance(record, dict):
            raise RetentionError("Invalid retention record")
        since = record.get("since")
        identity = record.get("fingerprint")
        if (
            isinstance(since, bool)
            or not isinstance(since, (int, float))
            or not math.isfinite(since)
            or since < 0
            or not isinstance(identity, list)
            or len(identity) != 3
            or any(
                isinstance(i, bool) or not isinstance(i, int) or i < 0 for i in identity
            )
        ):
            raise RetentionError("Invalid retention timestamp/file identity")
    return state["pending"]


def write_state(path, kind, pending):
    # Same-directory replace plus fsync keeps old state intact on a failed write.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=".retention-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(
                {"version": 1, "kind": kind, "pending": pending}, stream, sort_keys=True
            )
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def cleanup(config, root, references=None, *, now=None, state_path=None):
    enabled, days = policy(config)
    if not enabled:
        return
    if root.is_symlink():
        raise RetentionError("Mirror root must not be a symlink")
    now = time.time() if now is None else now
    state_path = state_path or root.parent / ".repo-retention.json"
    previous = read_state(state_path, config["type"])
    # Parse the complete current reference set before changing state or files.
    references = current_references(config, root) if references is None else references
    for name in references:
        if not package_file(root, name).is_file():
            raise RetentionError("Referenced package disappeared; cleanup refused")
    present = dict(candidates(root, config["type"]))
    pending = {}
    for name, identity in present.items():
        if name in references:
            continue
        old = previous.get(name)
        pending[name] = (
            old
            if old and old["fingerprint"] == identity
            else {"since": now, "fingerprint": identity}
        )
    # Never delete if state cannot be persisted. Retain expired records until
    # deletion succeeds so process restarts retry them safely.
    write_state(state_path, config["type"], pending)
    deleted = 0
    deleted_bytes = 0
    for name, record in list(pending.items()):
        if now - record["since"] < days * 86400:
            continue
        path = package_file(root, name)
        if path.exists() and fingerprint(path) == record["fingerprint"]:
            deleted_bytes += path.stat().st_size
            path.unlink()
            deleted += 1
            del pending[name]
    write_state(state_path, config["type"], pending)
    print(
        f"Retention: deleted {deleted} expired package files; retaining {len(pending)} unreferenced files",
        flush=True,
    )
    return {
        "deleted_files": deleted,
        "deleted_apparent_bytes": deleted_bytes,
        "pending_files": len(pending),
        "pending_apparent_bytes": sum(
            record["fingerprint"][1] for record in pending.values()
        ),
        "earliest_eligible_at": min(
            (record["since"] + days * 86400 for record in pending.values()),
            default=None,
        ),
    }
