"""RPM mirrors: download only new packages, verify before publishing, commit repomd.xml last.

A sync stages upstream metadata and new packages beside the live tree, checks every
staged file against the checksums in that metadata, checks RPM signatures, and only
then promotes. Packages already published by an earlier verified sync are reused in
place: when a package's file identity (inode, size, modification time) still
matches the record written after that sync, and upstream still lists the same
checksum, neither its bytes nor its signature are read again. Any mismatch, a
missing or unreadable record, changed signing keys, or an expired full-verification
interval falls back to hashing and signature-checking the published file.

New packages download into a download cache beside the repository
(".rpm-downloads"), not into the sync's temporary staging directory, so a failed
or killed sync keeps them: the next attempt checks each cached file against the
upstream checksum and downloads only what is missing. A package cut off partway
is kept as "<name>.part" and resumed with an HTTP Range request. If upstream
removes packages while a long sync runs (an updates repository can churn faster
than a first sync finishes), the sync re-reads upstream metadata and continues
with the new package list. Cached files carry no trust of their own: every one is
checksum-verified before use and signature-checked before publication.

Upstream errors that pass (HTTP 5xx, 429, timeouts, dropped connections) do not
end a sync: a package that still fails after its own retries is set aside while
the others download, then retried after a pause, twice. Only packages that keep
failing fail the sync, and their finished neighbours stay in the cache. Metadata
that cannot be read (a redirector error, or a mirror caught mid-update serving a
repomd.xml whose files are not there yet) is read again after a pause.
"""

import hashlib
import http.client
import json
import math
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener

import apk_repository
import package_retention
from package_retention import XML_BASE, fingerprint, package_file, relative_path

REPO = "{http://linux.duke.edu/metadata/repo}"
ALGORITHMS = ("sha256", "sha384", "sha512")
METADATA_LIMIT = 4 * 1024**3
SIGNATURE_LIMIT = 64 * 1024
PACKAGE_LIMIT = 32 * 1024**3
PARALLEL_DOWNLOADS = 3
ATTEMPTS = 4
FULL_VERIFY_DAYS = 30
STATE_NAME = ".rpm-verified.json"
CACHE_NAME = ".rpm-downloads"
METADATA_ROUNDS = 3
ROUND_DELAY = 60  # Seconds before metadata is read again.
DEFERRED_DELAYS = (60, 300)  # Pauses before each later try of failing packages.
MAX_RETRY_AFTER = 120
RETRY_STATUSES = {408, 416, 425, 429}


class Gone(Exception):
    """Upstream no longer serves a package listed in the metadata being synced."""


class Incomplete(ValueError):
    """A download stopped early; what arrived is kept for resume."""


class RoundRetry(Exception):
    """This pass cannot finish against the metadata it read; read it again."""


def missing(error):
    if isinstance(error, HTTPError):
        return error.code in (404, 410)
    return isinstance(error, URLError) and isinstance(error.reason, FileNotFoundError)


def transient(error):
    """Whether an error is upstream trouble that may pass, worth trying again later.

    Certificate failures, unsafe redirects, oversized or mismatching files and
    local errors (a full disk) are not: they fail the sync at once.
    """
    if isinstance(error, HTTPError):
        return error.code in RETRY_STATUSES or 500 <= error.code < 600
    if isinstance(error, URLError):
        return not isinstance(
            error.reason, (FileNotFoundError, ssl.SSLCertVerificationError)
        )
    return isinstance(
        error, (Incomplete, TimeoutError, ConnectionError, http.client.HTTPException)
    )


def retry_delay(attempt, error):
    """Seconds to wait: the server's Retry-After when it gives one, else backoff."""
    if isinstance(error, HTTPError) and error.headers is not None:
        value = error.headers.get("Retry-After", "").strip()
        if value.isdigit():
            return min(int(value), MAX_RETRY_AFTER)
    return 2**attempt


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


def settings(config):
    rpm = config["rpm"]
    method = apk_repository.method(rpm, "RPM")
    url = urlsplit(rpm["baseurl"])
    # Network base URLs must match the configured method; file:// stays available
    # for local fixtures (the chart schema only admits http/https).
    if url.scheme in apk_repository.METHODS and url.scheme != method:
        raise ValueError(
            "RPM baseurl must use the configured method (https unless method: http)"
        )
    if url.scheme not in (*apk_repository.METHODS, "file"):
        raise ValueError("RPM baseurl must use http, https or file")
    if url.username or url.password or url.query or url.fragment:
        raise ValueError(
            "RPM baseurl must not contain credentials, a query or a fragment"
        )
    days = rpm.get("fullVerifyDays", FULL_VERIFY_DAYS)
    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError("rpm.fullVerifyDays must be a non-negative integer")
    return rpm


def upstream(rpm, name):
    return rpm["baseurl"].rstrip("/") + "/" + quote(name, safe="/")


def fetch(url, destination, limit, expected=None):
    """Download with retries: redirectors may send each attempt to another mirror."""
    for attempt in range(1, ATTEMPTS + 1):
        try:
            apk_repository.download(url, destination, limit, expected, label="RPM")
            return
        except (OSError, ValueError, http.client.HTTPException) as error:
            if attempt == ATTEMPTS:
                raise
            print(f"Retrying {url} ({attempt}/{ATTEMPTS - 1}): {error}", flush=True)
            time.sleep(retry_delay(attempt, error))


def download_package(url, path, size):
    """Download to "<path>.part", resuming a partial file; rename only when complete.

    The caller checks the checksum: a resumed file whose earlier bytes came from a
    different mirror copy that differed would fail that check and be discarded.
    """
    part = path.with_name(path.name + ".part")
    if path.is_symlink() or part.is_symlink():
        raise ValueError("Unsafe RPM download path")
    path.parent.mkdir(parents=True, exist_ok=True)
    offset = part.stat().st_size if part.exists() else 0
    if offset > size:
        part.unlink()
        offset = 0
    request = Request(url)
    if 0 < offset < size:
        request.add_header("Range", f"bytes={offset}-")
    try:
        if offset == size:
            response = None
        else:
            response = build_opener(apk_repository.SecureRedirect()).open(
                request, timeout=60
            )
    except HTTPError as error:
        error.close()
        if error.code in (404, 410):
            raise Gone(url) from None
        if error.code == 416:  # The partial file does not fit upstream's copy.
            part.unlink(missing_ok=True)
        raise
    except URLError as error:
        if isinstance(error.reason, FileNotFoundError):
            raise Gone(url) from None
        raise
    if response is not None:
        with response:
            resumed = (
                offset
                and response.status == 206
                and response.headers.get("Content-Range", "").startswith(
                    f"bytes {offset}-"
                )
            )
            if offset and not resumed:
                offset = 0  # Range ignored: the server is sending the whole file.
            total = offset
            with part.open("ab" if resumed else "wb") as output:
                try:
                    while chunk := response.read(1024 * 1024):
                        total += len(chunk)
                        if total > size:
                            output.close()
                            part.unlink()
                            raise ValueError("Oversized RPM download")
                        output.write(chunk)
                except http.client.HTTPException as error:
                    # A dropped connection: keep what arrived for the next attempt.
                    interrupted = error
                else:
                    interrupted = None
                output.flush()
                os.fsync(output.fileno())
            if interrupted is not None:
                raise Incomplete(
                    f"Interrupted RPM download (kept for resume): {interrupted!r}"
                )
            if total != size:
                raise Incomplete(
                    f"Truncated RPM download ({total} of {size} bytes; kept for resume)"
                )
    os.replace(part, path)


def fetch_package(rpm, cache, name, expected, size):
    """Make the cache hold a checksum-verified copy; return True if it was cached."""
    path = package_file(cache, name)
    if path.exists():
        if not path.is_symlink() and path.is_file() and matches(path, expected, size):
            return True
        path.unlink()
    url = upstream(rpm, name)
    for attempt in range(1, ATTEMPTS + 1):
        try:
            download_package(url, path, size)
            if matches(path, expected, size):
                return False
            path.unlink()
            raise ValueError("RPM package checksum mismatch: " + name)
        except (Gone, OSError, ValueError, http.client.HTTPException) as error:
            if attempt == ATTEMPTS:
                raise
            print(f"Retrying {url} ({attempt}/{ATTEMPTS - 1}): {error}", flush=True)
            time.sleep(retry_delay(attempt, error))


def download_cache(target):
    cache = target.parent / CACHE_NAME
    if cache.is_symlink() or (cache.exists() and not cache.is_dir()):
        raise ValueError("Unsafe RPM download cache")
    cache.mkdir(exist_ok=True)
    return cache


def adopt_stale_staging(target, cache):
    """Keep the packages of syncs that were killed; drop the rest of their staging.

    Callers hold the mirror write lock, so no staging directory is in use. Earlier
    releases downloaded packages into staging, laid out as upstream paths.
    """
    adopted = 0
    for stale in sorted(target.parent.glob(".rpm-staging-*")):
        if stale.is_symlink() or not stale.is_dir():
            raise ValueError("Unsafe RPM staging directory: " + stale.name)
        root = stale / "repository"
        if root.is_dir() and not root.is_symlink():
            for directory, dirs, names in os.walk(root, followlinks=False):
                dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
                for file in names:
                    source = Path(directory) / file
                    if not file.endswith(".rpm") or source.is_symlink():
                        continue
                    try:
                        destination = package_file(
                            cache, source.relative_to(root).as_posix()
                        )
                    except package_retention.RetentionError:
                        continue
                    if not destination.exists():
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(source, destination)
                        adopted += 1
        shutil.rmtree(stale)
    if adopted:
        print(
            f"Kept {adopted} packages from interrupted syncs in the download cache",
            flush=True,
        )


def checksum(value, label):
    if value is None:
        raise ValueError(label + " has no checksum")
    algorithm, hexdigest = value[0].lower(), value[1].lower()
    if algorithm not in ALGORITHMS:
        raise ValueError(label + " uses an unsupported checksum: " + algorithm)
    if not re.fullmatch(r"[0-9a-f]+", hexdigest) or len(hexdigest) != (
        hashlib.new(algorithm).digest_size * 2
    ):
        raise ValueError(label + " has a malformed checksum")
    return [algorithm, hexdigest]


def matches(path, expected, size):
    if size is not None and path.stat().st_size != size:
        return False
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, expected[0]).hexdigest() == expected[1]


def metadata_signature(rpm, repomd, signature):
    import pacman_repository

    with tempfile.TemporaryDirectory(prefix="rpm-metadata-keys-") as home:
        pacman_repository.command(
            Path(home), ["--import"], input=rpm["signingKeys"].encode()
        )
        try:
            pacman_repository.signature((Path(home), set()), signature, repomd)
        except ValueError:
            raise ValueError("Untrusted RPM repository metadata signature") from None


def fetch_metadata(rpm, stage):
    repomd = package_file(stage, "repodata/repomd.xml")
    fetch(upstream(rpm, "repodata/repomd.xml"), repomd, METADATA_LIMIT)
    if rpm.get("metadataGpgcheck", False):
        signature = package_file(stage, "repodata/repomd.xml.asc")
        fetch(upstream(rpm, "repodata/repomd.xml.asc"), signature, SIGNATURE_LIMIT)
        metadata_signature(rpm, repomd, signature)
    entries = {}
    for data in ET.parse(repomd).getroot().findall(REPO + "data"):
        location = data.find(REPO + "location")
        size = data.find(REPO + "size")
        if location is None or "href" not in location.attrib:
            raise ValueError("RPM metadata entry has no location")
        if XML_BASE in location.attrib:
            raise ValueError("RPM metadata xml:base locations are not supported")
        name = relative_path(location.attrib["href"], encoded=True)
        if (
            not name.startswith("repodata/")
            or name in ("repodata/repomd.xml", "repodata/repomd.xml.asc")
            or name.endswith(".rpm")
            or name in entries
        ):
            raise ValueError("Unsafe or duplicate RPM metadata location: " + name)
        value = data.find(REPO + "checksum")
        entries[name] = (
            checksum(
                (value.attrib.get("type", ""), value.text or "")
                if value is not None
                else None,
                "RPM metadata " + name,
            ),
            int(size.text) if size is not None else None,
        )

    def one(item):
        name, (expected, size) = item
        path = package_file(stage, name)
        fetch(upstream(rpm, name), path, METADATA_LIMIT, size)
        if not matches(path, expected, size):
            raise ValueError("RPM metadata checksum mismatch: " + name)

    for _ in parallel(one, entries.items()):
        pass


def parallel(function, items):
    items = list(items)
    with ThreadPoolExecutor(max_workers=PARALLEL_DOWNLOADS) as pool:
        futures = [pool.submit(function, item) for item in items]
        try:
            for number, future in enumerate(as_completed(futures), 1):
                future.result()
                yield number
        finally:
            for future in futures:
                future.cancel()


def upstream_packages(stage):
    packages = {}
    for name, record in package_retention.rpm_packages(stage).items():
        if record["base"] is not None:
            raise ValueError(
                "RPM package xml:base locations are not supported: " + name
            )
        if not name.endswith(".rpm"):
            raise ValueError("RPM package location must end in .rpm: " + name)
        if record["size"] is None:
            raise ValueError("RPM package has no size: " + name)
        packages[name] = (
            checksum(record["checksum"], "RPM package " + name),
            record["size"],
        )
    return packages


def keys_id(rpm):
    return hashlib.sha256(rpm["signingKeys"].encode()).hexdigest()


def load_state(path, keys, days, now):
    """Return (records, verified_at, reason for a full verification or None)."""
    if path.is_symlink():
        raise ValueError("RPM verification record must not be a symlink")
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}, None, "no verification record"
    except (ValueError, UnicodeError):
        return {}, None, "unreadable verification record"
    try:
        if (
            not isinstance(state, dict)
            or state.get("version") != 1
            or state.get("kind") != "rpm"
            or not isinstance(state.get("keys"), str)
            or not isinstance(state.get("packages"), dict)
        ):
            raise ValueError
        verified_at = state.get("verifiedAt")
        if (
            isinstance(verified_at, bool)
            or not isinstance(verified_at, (int, float))
            or not math.isfinite(verified_at)
        ):
            raise ValueError
        for name, record in state["packages"].items():
            relative_path(name)
            identity = record["fingerprint"]
            if (
                checksum(record["checksum"], "record") != record["checksum"]
                or not isinstance(identity, list)
                or len(identity) != 3
                or any(
                    isinstance(i, bool) or not isinstance(i, int) or i < 0
                    for i in identity
                )
            ):
                raise ValueError
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        package_retention.RetentionError,
    ):
        return {}, None, "invalid verification record"
    if state["keys"] != keys:
        return {}, None, "signing keys changed"
    if days == 0 or not 0 <= now - verified_at < days * 86400:
        return state["packages"], verified_at, "scheduled full verification"
    return state["packages"], verified_at, None


def write_state(path, state):
    # Same-directory replace plus fsync keeps the old record intact on a failed write.
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", dir=path.parent, prefix=".rpm-verified-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            json.dump(state, stream, sort_keys=True, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def plan(packages, target, records, full):
    """Split upstream packages into reused, re-verified in place, and downloaded."""
    reuse, recheck, download = [], [], []
    for name, (expected, size) in sorted(packages.items()):
        live = package_file(target, name)
        if not live.exists():
            download.append(name)
            continue
        if not live.is_file():
            raise ValueError("Published RPM path is not a regular file: " + name)
        record = records.get(name)
        if record is not None and record["fingerprint"] == fingerprint(live):
            # The published bytes are the recorded ones: a new checksum means upstream
            # changed the bytes at an existing package URL.
            if record["checksum"] != expected or record["fingerprint"][1] != size:
                raise ValueError(
                    "Upstream changed an existing RPM package URL: " + name
                )
            if not full:
                reuse.append(name)
                continue
        recheck.append(name)
    return reuse, recheck, download


def sync(config, target, event, run, now=None):
    rpm = settings(config)
    retain = package_retention.policy(config)[0]
    now = time.time() if now is None else now
    state_path = target.parent / STATE_NAME
    keys = keys_id(rpm)
    cache = download_cache(target)
    adopt_stale_staging(target, cache)
    for metadata_round in range(1, METADATA_ROUNDS + 1):
        try:
            references = sync_round(
                rpm, target, cache, state_path, keys, retain, now, event, run
            )
        except RoundRetry as retry:
            reason = str(retry)
            print(reason, flush=True)
            if metadata_round < METADATA_ROUNDS:
                print(
                    f"Re-reading upstream metadata in {ROUND_DELAY}s"
                    f" ({metadata_round}/{METADATA_ROUNDS - 1})",
                    flush=True,
                )
                time.sleep(ROUND_DELAY)
            continue
        # Everything still cached is published (a second link) or obsolete.
        shutil.rmtree(cache)
        return references
    raise ValueError(
        f"Upstream metadata did not settle after {METADATA_ROUNDS} reads ({reason});"
        " downloads are kept for the next attempt"
    )


def sync_round(rpm, target, cache, state_path, keys, retain, now, event, run):
    """One pass over current upstream metadata; RoundRetry if it needs a re-read."""
    # Staging shares the volume so promotion uses atomic same-filesystem renames.
    with (
        tempfile.TemporaryDirectory(
            prefix=".rpm-staging-", dir=target.parent
        ) as temporary,
        tempfile.TemporaryDirectory(prefix="rpm-trust-") as trust,
    ):
        stage = Path(temporary) / "repository"
        stage.mkdir()
        event("metadata")
        try:
            fetch_metadata(rpm, stage)
        except (OSError, http.client.HTTPException) as error:
            if not (transient(error) or missing(error)):
                raise
            raise RoundRetry(f"Could not read upstream metadata: {error}") from error
        packages = upstream_packages(stage)
        records, verified_at, reason = load_state(
            state_path, keys, rpm.get("fullVerifyDays", FULL_VERIFY_DAYS), now
        )
        full = reason is not None
        reuse, recheck, download = plan(packages, target, records, full)
        print(
            f"RPM plan: {len(packages)} packages; reusing {len(reuse)} verified, "
            f"re-verifying {len(recheck)} published, downloading {len(download)}"
            + (f" (full verification: {reason})" if full else ""),
            flush=True,
        )

        if download:
            event("packages")
            gone, cached, deferred = [], [], {}

            def one(name):
                expected, size = packages[name]
                try:
                    if fetch_package(rpm, cache, name, expected, size):
                        cached.append(name)
                except Gone:
                    gone.append(name)
                except (OSError, ValueError, http.client.HTTPException) as error:
                    if not transient(error):
                        raise
                    deferred[name] = error  # Tried again once the rest are done.

            def vanished():
                if gone:
                    raise RoundRetry(
                        f"{len(gone)} packages disappeared upstream during the sync,"
                        f" for example {gone[0]}"
                    )

            for number in parallel(one, download):
                if number % 100 == 0 or number == len(download):
                    notes = [f"{len(cached)} from the download cache"] if cached else []
                    if deferred:
                        notes.append(f"{len(deferred)} set aside after upstream errors")
                    print(
                        f"Downloaded {number}/{len(download)} packages"
                        + (f" ({', '.join(notes)})" if notes else ""),
                        flush=True,
                    )
            vanished()
            for later, delay in enumerate(DEFERRED_DELAYS, 1):
                if not deferred:
                    break
                name, error = next(iter(deferred.items()))
                print(
                    f"{len(deferred)} packages failed with upstream errors that may"
                    f" pass, for example {name}: {error}; trying them again in"
                    f" {delay}s ({later}/{len(DEFERRED_DELAYS)})",
                    flush=True,
                )
                time.sleep(delay)
                again = list(deferred)
                deferred.clear()
                for _ in parallel(one, again):
                    pass
                print(
                    f"Downloaded {len(again) - len(deferred)}/{len(again)}"
                    " set-aside packages",
                    flush=True,
                )
                vanished()
            if deferred:
                name, error = next(iter(deferred.items()))
                raise RuntimeError(
                    f"{len(deferred)} packages kept failing with upstream errors"
                    f" after {len(DEFERRED_DELAYS)} later tries, for example"
                    f" {name}: {error}; downloads are kept for the next attempt"
                )

        # Use an isolated writable RPM trust database; no container-root access or
        # modification of the image's RPM database is needed.
        event("verification")
        keyfile = Path(trust) / "keys.asc"
        keyfile.write_text(rpm["signingKeys"])
        db = Path(trust) / "rpmdb"
        db.mkdir()
        run(["rpmkeys", "--dbpath", db, "--import", keyfile])
        fetched = set(download)
        processed, verified_bytes = len(reuse), 0
        for name in sorted([*recheck, *download]):
            expected, size = packages[name]
            path = package_file(cache if name in fetched else target, name)
            if name not in fetched and not matches(path, expected, size):
                raise ValueError(
                    "Published RPM differs from upstream checksum (upstream changed an"
                    " existing package URL, or the published file was modified): "
                    + name
                )
            result = run(
                ["rpmkeys", "--dbpath", db, "--checksig", path],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if "signatures OK" not in result.stdout:
                raise RuntimeError(
                    f"Package lacks a trusted signature: {path}: {result.stdout}"
                )
            processed += 1
            verified_bytes += size
            if processed % 100 == 0 or processed == len(packages):
                event(
                    "verification",
                    packages_processed=processed,
                    packages_total=len(packages),
                    bytes_verified=verified_bytes,
                )
        if processed == len(reuse):
            event(
                "verification",
                packages_processed=processed,
                packages_total=len(packages),
                bytes_verified=0,
            )

        # Link verified downloads into staging; the cache keeps its link until the
        # sync succeeds, so a failed promotion loses nothing.
        for name in download:
            staged = package_file(stage, name)
            staged.parent.mkdir(parents=True, exist_ok=True)
            os.link(package_file(cache, name), staged)
        references = set(packages)
        promote(stage, target, references, retain)
        # Record only what this sync verified or carried over from a matching record.
        verified, reused = {}, set(reuse)
        for name, (expected, _size) in packages.items():
            if name in reused:
                verified[name] = records[name]
            else:
                verified[name] = {
                    "checksum": expected,
                    "fingerprint": fingerprint(package_file(target, name)),
                }
        write_state(
            state_path,
            {
                "version": 1,
                "kind": "rpm",
                "keys": keys,
                "verifiedAt": now if full else verified_at,
                "packages": verified,
            },
        )
        return references


def promote(stage, target, references, retain):
    files = []
    for directory, dirs, names in os.walk(stage, followlinks=False):
        for name in dirs:
            if (Path(directory) / name).is_symlink():
                raise ValueError("Symlink in RPM staging")
        for name in names:
            source = Path(directory) / name
            relative = source.relative_to(stage).as_posix()
            if source.suffix == ".rpm" and relative not in references:
                continue
            if source.is_symlink() or not source.is_file():
                raise ValueError("Non-regular RPM staging file")
            destination = package_file(target, relative)
            # Existing package URLs must never silently change their bytes.
            if (
                relative in references
                and destination.exists()
                and digest(source) != digest(destination)
            ):
                raise ValueError("Upstream changed an existing RPM package URL")
            files.append((source, destination, relative))
    if not any(relative == "repodata/repomd.xml" for _, _, relative in files):
        raise ValueError("Missing RPM publication metadata")
    for source, destination, relative in sorted(
        files, key=lambda item: item[2] == "repodata/repomd.xml"
    ):
        destination.parent.mkdir(parents=True, exist_ok=True)
        with source.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(source, destination)
    if not retain:
        for path in target.rglob("*.rpm"):
            relative = path.relative_to(target).as_posix()
            if relative not in references:
                package_file(target, relative).unlink()
