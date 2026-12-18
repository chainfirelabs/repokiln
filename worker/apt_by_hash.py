"""Publish immutable APT indexes before debmirror exposes a new Release."""

import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import time
from pathlib import Path

import package_retention


def aliases(staged, target, inventory=None):
    """Only publish downloaded indexes whose bytes match the signed Release."""
    active = set()
    releases = list((staged / "dists").rglob("Release"))
    if not releases:
        raise RuntimeError("No APT Release metadata found")
    for release in releases:
        base = release.parent.relative_to(staged)
        fields = list(package_retention.paragraphs(release))
        if len(fields) != 1:
            raise RuntimeError("Invalid APT Release metadata")
        for algorithm in ("SHA256", "SHA512"):
            seen = set()
            for entry in fields[0].get(algorithm, "").splitlines():
                if not entry.strip():
                    continue
                digest, size, name = entry.split()
                relative = package_retention.relative_path(name)
                if (
                    relative in seen
                    or not re.fullmatch(
                        "[0-9a-f]{"
                        + str(hashlib.new(algorithm.lower()).digest_size * 2)
                        + "}",
                        digest,
                    )
                    or not size.isdecimal()
                ):
                    raise RuntimeError("Invalid APT index checksum")
                seen.add(relative)
                if "by-hash" in Path(relative).parts:
                    continue
                try:
                    source = package_retention.metadata_file(
                        staged, str(base / relative)
                    )
                except FileNotFoundError:
                    try:
                        source = package_retention.metadata_file(
                            target, str(base / relative)
                        )
                    except FileNotFoundError:
                        continue  # Unselected architectures/components are not mirrored.
                    try:
                        package_retention.verify_index(
                            source, algorithm.lower(), digest, int(size)
                        )
                    except package_retention.RetentionError:
                        continue  # Old local index not selected by this new Release.
                package_retention.verify_index(
                    source, algorithm.lower(), digest, int(size)
                )
                destination = (
                    base / Path(relative).parent / "by-hash" / algorithm / digest
                )
                path = package_retention.package_file(target, str(destination))
                path.parent.mkdir(parents=True, exist_ok=True)
                if path.exists():
                    package_retention.verify_index(
                        path, algorithm.lower(), digest, int(size)
                    )
                else:
                    fd, temporary = tempfile.mkstemp(
                        prefix=".by-hash-", dir=path.parent
                    )
                    try:
                        with os.fdopen(fd, "wb") as output, source.open("rb") as stream:
                            shutil.copyfileobj(stream, output)
                            output.flush()
                            os.fsync(output.fileno())
                        package_retention.verify_index(
                            Path(temporary), algorithm.lower(), digest, int(size)
                        )
                        os.chmod(temporary, 0o644)
                        os.replace(temporary, path)
                    finally:
                        Path(temporary).unlink(missing_ok=True)
                active.add(destination.as_posix())
                if inventory is not None:
                    inventory[str(base / relative) + "/" + algorithm] = (
                        destination.as_posix()
                    )
    return active


def cleanup(config, target, now=None):
    """Expire superseded indexes only after a successful sync and a grace period."""
    inventory = {}
    active = aliases(target, target, inventory)
    enabled, days = package_retention.policy(config)
    grace = (days if enabled else 1) * 86400
    now = time.time() if now is None else now
    state = target.parent / ".apt-by-hash.json"
    saved = json.loads(state.read_text()) if state.exists() else {}
    pending = saved.get("pending", {})
    history = {}
    protected = set(active)
    for key, current in inventory.items():
        previous = saved.get("history", {}).get(key, [])
        history[key] = [current] + [item for item in previous if item != current][:2]
        protected.update(history[key])
    remaining = {}
    expired = []
    for path in (target / "dists").rglob("*"):
        relative = path.relative_to(target).as_posix()
        if not re.fullmatch(
            r"dists/.+/by-hash/(SHA256/[0-9a-f]{64}|SHA512/[0-9a-f]{128})", relative
        ):
            continue
        path = package_retention.package_file(target, relative)
        if not path.is_file() or relative in active:
            continue
        since = pending.get(relative, now)
        if not isinstance(since, (int, float)) or isinstance(since, bool):
            raise TypeError("Invalid APT by-hash retention state")
        remaining[relative] = since
        if now - since >= grace and relative not in protected:
            expired.append(path)
    # Persist the first-observed-unreferenced timestamp before removing anything.
    fd, temporary = tempfile.mkstemp(prefix=".apt-by-hash-", dir=state.parent)
    try:
        with os.fdopen(fd, "w") as output:
            json.dump({"pending": remaining, "history": history}, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, state)
    finally:
        Path(temporary).unlink(missing_ok=True)
    for path in expired:
        path.unlink()


# debmirror strips a leading "/" from --root, so "root: /" (an archive at the
# top of its host, such as apt.releases.hashicorp.com) leaves an empty root and
# "https://host//dists/...", which some servers answer with 404.
URL_LINE = 'my $url="$download_method://${host}/${remoteroot}/${file}";'
ROOTLESS_URL_LINE = (
    'my $url="$download_method://${host}/"'
    ' . (length $remoteroot ? "${remoteroot}/" : "") . $file;'
)


def install_hook(path):
    """Fail the image build if the upstream publication boundary has changed."""
    marker = 'say("Everything OK. Moving meta files ...");'
    source = path.read_text()
    if source.count(marker) != 1:
        raise RuntimeError("Unsupported debmirror publication boundary")
    if source.count(URL_LINE) != 1:
        raise RuntimeError("Unsupported debmirror download URL construction")
    hook = (
        'system("/usr/bin/python3", "/usr/local/bin/apt_by_hash.py", '
        '"$mirrordir/$tempdir", "$mirrordir") == 0 '
        'or die "APT by-hash publication failed\\n";\n'
    )
    source = source.replace(URL_LINE, ROOTLESS_URL_LINE)
    path.write_text(source.replace(marker, hook + marker))


if __name__ == "__main__":
    if sys.argv[1] == "--install-hook":
        install_hook(Path(sys.argv[2]))
    else:
        aliases(Path(sys.argv[1]), Path(sys.argv[2]))
