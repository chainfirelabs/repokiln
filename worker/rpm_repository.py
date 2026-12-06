"""Publish only fully verified RPM downloads; commit repomd.xml last."""

import hashlib
import os
from pathlib import Path

from package_retention import package_file


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").digest()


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
