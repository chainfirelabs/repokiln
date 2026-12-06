"""Verify one small real Arch package in the freshly built worker image.
See charts/repokiln/README.md for the Docker invocation; downloads public data.
"""

import pathlib
import sys
import tempfile

sys.path.insert(0, "/usr/local/bin")
import pacman_repository as p

root = pathlib.Path(tempfile.mkdtemp())
base = "https://geo.mirror.pkgbuild.com/core/os/x86_64/"
config = {
    "type": "pacman",
    "pacman": {
        "baseurl": "https://geo.mirror.pkgbuild.com",
        "repositories": ["core"],
        "architectures": ["x86_64"],
        "includeFiles": True,
    },
}
p.apk_repository.download(base + "core.db", root / "core.db", p.INDEX_LIMIT)
p.apk_repository.download(base + "core.files", root / "core.files", p.INDEX_LIMIT)
records = p.records(root / "core.db", "x86_64")
files = p.records(root / "core.files", "x86_64")
assert {
    name: {k: v for k, v in entry.items() if k != "signature"}
    for name, entry in records.items()
} == {
    name: {k: v for k, v in entry.items() if k != "signature"}
    for name, entry in files.items()
}
print("REAL ARCH PACKAGE/FILE DATABASES AGREE", len(records), "packages")
name = next(n for n, e in records.items() if e["name"] == "filesystem")
entry = records[name]
p.apk_repository.download(base + name, root / name, p.PACKAGE_LIMIT, entry["size"])
if entry["signature"] is not None:
    (root / (name + ".sig")).write_bytes(entry["signature"])
else:
    p.apk_repository.download(
        base + name + ".sig", root / (name + ".sig"), p.SIGNATURE_LIMIT
    )
with p.keys(config) as trust:
    p.signature(trust, root / (name + ".sig"), root / name)
assert p.digest(root / name) == entry["sha256"]
p.package_identity(root / name, entry)
print("REAL ARCH SIGNED PACKAGE / CHECKSUM / IDENTITY VERIFIED", name, entry["size"])
