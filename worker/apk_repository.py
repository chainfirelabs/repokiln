"""Alpine APK mirrors: native signed index/package verification, no script execution."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

import package_retention

APK = "/usr/local/bin/apk"
DEFAULT_KEYS = Path("/usr/share/repokiln/alpine-keys")
INDEX_LIMIT = 64 * 1024 * 1024
JSON_LIMIT = 128 * 1024 * 1024
PACKAGE_LIMIT = 32 * 1024**3
METHODS = ("https", "http")


def method(value, label):
    """Upstream transport: HTTPS unless plain HTTP is explicitly selected."""
    chosen = value.get("method", "https")
    if chosen not in METHODS:
        raise ValueError("Invalid " + label + " method")
    return chosen


def upstream_url(value, label):
    """Validate baseurl against the configured method; signatures carry trust."""
    url = urlsplit(value.get("baseurl", ""))
    if (
        url.scheme != method(value, label)
        or not url.hostname
        or url.username
        or url.password
        or url.query
        or url.fragment
    ):
        raise ValueError(
            label
            + " upstream URL must use the configured method (https unless"
            " method: http) and contain no credentials"
        )


def settings(config):
    if config.get("mode") == "hosted" or config.get("publishing", {}).get("enabled"):
        raise ValueError("APK hosted publishing is not supported")
    value = config["apk"]
    for field, pattern in [
        ("branches", r"(v[0-9]+\.[0-9]+|edge)"),
        ("repositories", r"[a-z][a-z0-9_-]*"),
        ("architectures", r"[a-z0-9_]+"),
    ]:
        entries = value.get(field)
        if (
            not isinstance(entries, list)
            or not entries
            or len(entries) != len(set(entries))
            or not all(isinstance(x, str) and re.fullmatch(pattern, x) for x in entries)
        ):
            raise ValueError("Invalid APK " + field)
    if value.get("indexFormat", "v2") not in ("v2", "v3"):
        raise ValueError("Invalid APK indexFormat")
    method(value, "APK")
    if config.get("mode", "mirror") != "replica":
        upstream_url(value, "APK")
    return value


@contextmanager
def keys(config):
    supplied = settings(config).get("signingKeys", {})
    if not isinstance(supplied, dict):
        raise TypeError("APK signingKeys must map public key filenames to content")
    with tempfile.TemporaryDirectory(prefix="apk-keys-") as tmp:
        folder = Path(tmp)
        if supplied:
            for name, data in supplied.items():
                if (
                    not re.fullmatch(r"[A-Za-z0-9_.+@-]+\.pub", name)
                    or name.startswith(".")
                    or not isinstance(data, str)
                    or "PRIVATE KEY" in data
                ):
                    raise ValueError("Invalid APK public key")
                (folder / name).write_text(data)
        else:
            for source in DEFAULT_KEYS.glob("*.pub"):
                shutil.copyfile(source, folder / source.name)
        if not list(folder.iterdir()):
            raise ValueError("No trusted Alpine public keys available")
        yield folder


def command(keydir, args, *, stdout=subprocess.PIPE):
    return subprocess.run(
        [APK, "--keys-dir", str(keydir), *map(str, args)],
        check=True,
        stdout=stdout,
        stderr=subprocess.PIPE,
        timeout=300,
    )


def records(index, fmt, arch, keydir):
    if index.is_symlink() or index.stat().st_size > INDEX_LIMIT:
        raise ValueError("Unsafe APK index")
    command(keydir, ["verify", index])
    with tempfile.TemporaryDirectory(prefix="apk-index-") as tmp:
        adb = Path(tmp) / "index.adb"
        if fmt == "v2":
            with adb.open("wb") as stream:
                command(keydir, ["convndx", index], stdout=stream)
        else:
            adb = index
        output = Path(tmp) / "index.json"
        with output.open("wb") as stream:
            command(keydir, ["adbdump", "--format", "json", adb], stdout=stream)
        if output.stat().st_size > JSON_LIMIT:
            raise ValueError("APK metadata too large")
        document = json.loads(output.read_text())
    if document.get("pkgname-spec") not in (None, "${name}-${version}.apk"):
        raise ValueError("Custom APK package paths are not supported")
    result = {}
    packages = document.get("packages")
    if not isinstance(packages, list) or len(packages) > 300000:
        raise ValueError("Invalid APK package count")
    for entry in packages:
        name, version = entry["name"], entry["version"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+~-]*", name) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.+~:-]*", version
        ):
            raise ValueError("Unsafe APK package identity")
        if entry.get("arch") not in (arch, "noarch"):
            raise ValueError("APK index architecture mismatch")
        size = entry["file-size"]
        if (
            isinstance(size, bool)
            or not isinstance(size, int)
            or not 0 < size <= PACKAGE_LIMIT
            or not entry.get("hashes")
        ):
            raise ValueError("Invalid APK package identity/size")
        filename = name + "-" + version + ".apk"
        if filename in result:
            raise ValueError("Duplicate APK package identity")
        result[filename] = {"name": name, "version": version, "size": size}
    return result


def cells(config):
    value = settings(config)
    for branch in value["branches"]:
        for repo in value["repositories"]:
            for arch in value["architectures"]:
                yield branch, repo, arch


def index_name(config):
    return (
        "APKINDEX.tar.gz"
        if settings(config).get("indexFormat", "v2") == "v2"
        else "Packages.adb"
    )


def referenced(config, root):
    result = set()
    with keys(config) as keydir:
        for branch, repo, arch in cells(config):
            relative = Path(branch) / repo / arch
            index = root / relative / index_name(config)
            # Every configured branch/repository/architecture must have a verified index.
            if any(
                (root / Path(*relative.parts[:n])).is_symlink() for n in range(1, 4)
            ):
                raise ValueError("Unsafe APK repository path")
            for name in records(
                index, settings(config).get("indexFormat", "v2"), arch, keydir
            ):
                result.add((relative / name).as_posix())
    return result


def verify_packages(config, repo_root, arch, entries, keydir):
    # Native fetch binds package metadata identity and payload checksums to the
    # signed index. stdout is discarded, so it never installs/extracts scripts or
    # duplicates package bytes on disk. Repository access is local-files only.
    args = [
        "--arch",
        arch,
        "--repositories-file",
        "/dev/null",
        "-X",
        str((repo_root / arch / index_name(config)).resolve()),
        "--no-network",
        "--no-cache",
        "fetch",
        "--stdout",
        "--match",
        "package",
    ]
    for offset in range(0, len(entries), 100):
        batch = entries[offset : offset + 100]
        for entry in batch:
            path = repo_root / arch / (entry["name"] + "-" + entry["version"] + ".apk")
            if (
                path.is_symlink()
                or not path.is_file()
                or path.stat().st_size != entry["size"]
            ):
                raise ValueError("APK referenced package missing or wrong size")
        command(
            keydir,
            [*args, *(e["name"] + "-" + e["version"] for e in batch)],
            stdout=subprocess.DEVNULL,
        )


def validate(config, root):
    count = 0
    with keys(config) as keydir:
        for branch, repo, arch in cells(config):
            base = root / branch / repo
            entries = records(
                base / arch / index_name(config),
                settings(config).get("indexFormat", "v2"),
                arch,
                keydir,
            )
            verify_packages(config, base, arch, list(entries.values()), keydir)
            count += len(entries)
    return count


class SecureRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlsplit(newurl)
        # Plain HTTP is only followed from an HTTP request: never downgrade HTTPS.
        allowed = ("https",) if urlsplit(req.full_url).scheme == "https" else METHODS
        if parsed.scheme not in allowed or parsed.username or parsed.password:
            raise ValueError("Unsafe APK upstream redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, destination, limit, expected=None, label="APK"):
    if destination.is_symlink():
        raise ValueError("Unsafe " + label + " destination")
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with (
            build_opener(SecureRedirect()).open(url, timeout=60) as response,
            tempfile.NamedTemporaryFile(
                prefix=".apk-", dir=destination.parent, delete=False
            ) as output,
        ):
            temporary = Path(output.name)
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > limit or (expected is not None and total > expected):
                    raise ValueError("Oversized " + label + " download")
                output.write(chunk)
            if expected is not None and total != expected:
                raise ValueError("Truncated " + label + " download")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, destination)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def sync(config, target, event):
    value = settings(config)
    promotions = []
    # Stage all new indexes, retaining old served indexes until every cell passes.
    with (
        keys(config) as keydir,
        tempfile.TemporaryDirectory(prefix=".apk-indexes-", dir=target.parent) as tmp,
    ):
        stage = Path(tmp)
        for branch, repo, arch in cells(config):
            relative = Path(branch) / repo / arch
            package_retention.package_file(
                target, (relative / index_name(config)).as_posix()
            )
            staged = stage / relative
            staged.mkdir(parents=True)
            index = staged / index_name(config)
            baseurl = value["baseurl"].rstrip("/") + "/" + relative.as_posix() + "/"
            event("metadata")
            download(baseurl + index.name, index, INDEX_LIMIT)
            entries = records(index, value.get("indexFormat", "v2"), arch, keydir)
            for number, (name, entry) in enumerate(entries.items(), 1):
                destination = package_retention.package_file(
                    target, (relative / name).as_posix()
                )
                if (
                    not destination.is_file()
                    or destination.stat().st_size != entry["size"]
                ):
                    download(
                        baseurl + quote(name, safe=""),
                        destination,
                        PACKAGE_LIMIT,
                        entry["size"],
                    )
                os.link(destination, staged / name)
                if number % 100 == 0:
                    event(
                        "packages",
                        packages_processed=number,
                        packages_total=len(entries),
                    )
            packages = list(entries.values())
            for offset in range(0, len(packages), 100):
                batch = packages[offset : offset + 100]
                try:
                    verify_packages(config, staged.parent, arch, batch, keydir)
                except subprocess.CalledProcessError:
                    # Repair this batch once rather than redownloading the entire mirror.
                    for entry in batch:
                        name = entry["name"] + "-" + entry["version"] + ".apk"
                        destination = target / relative / name
                        download(
                            baseurl + quote(name, safe=""),
                            destination,
                            PACKAGE_LIMIT,
                            entry["size"],
                        )
                        (staged / name).unlink()
                        os.link(destination, staged / name)
                    verify_packages(config, staged.parent, arch, batch, keydir)
            promotions.append((index, target / relative / index.name))
            event(
                "verification",
                packages_processed=len(entries),
                packages_total=len(entries),
            )
        for source, dest in promotions:
            dest.parent.mkdir(parents=True, exist_ok=True)
            os.replace(source, dest)
