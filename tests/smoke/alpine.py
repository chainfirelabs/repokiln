"""Native v2/v3 signed-index, package-integrity and sync-publication smoke test.

Run in the freshly built Debian worker (uses internet for one small public APK):
  docker run --rm --entrypoint python3 -v "$PWD/tests/smoke/alpine.py:/smoke.py:ro" repokiln:apk-dev /smoke.py
Only disposable temporary data/keys are generated; no package is installed.
"""

import gzip
import io
import json
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import uuid
from unittest.mock import patch

sys.path.insert(0, "/usr/local/bin")
import apk_repository as apk
import replication_transfer as replication


def sign_v2(content, key, pub):
    signature = subprocess.check_output(
        ["openssl", "dgst", "-sha1", "-sign", str(key)], input=content
    )
    member = tarfile.TarInfo(".SIGN.RSA." + pub.name)
    member.size = len(signature)
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        archive.addfile(member, io.BytesIO(signature))
    # Signature tar stream must not contain an end-of-archive block.
    return (
        gzip.compress(stream.getvalue()[: 512 + ((len(signature) + 511) // 512) * 512])
        + content
    )


p = pathlib.Path(tempfile.mkdtemp())
d = p / "repository" / "v3.23" / "main" / "x86_64"
d.mkdir(parents=True)
u = "https://dl-cdn.alpinelinux.org/alpine/v3.23/main/x86_64/"
index = p / "original.tar.gz"
index.write_bytes(urllib.request.urlopen(u + "APKINDEX.tar.gz").read())
pre = ["apk", "--keys-dir", "/usr/share/repokiln/alpine-keys"]
a = p / "index.adb"
a.write_bytes(subprocess.check_output(pre + ["convndx", str(index)]))
r = next(
    x
    for x in json.loads(
        subprocess.check_output(pre + ["adbdump", "--format", "json", str(a)])
    )["packages"]
    if x["name"] == "alpine-baselayout-data"
)
package = d / (r["name"] + "-" + r["version"] + ".apk")
package.write_bytes(urllib.request.urlopen(u + package.name).read())
key = p / "test.rsa"
pub = p / "test.rsa.pub"
subprocess.run(
    ["openssl", "genrsa", "-out", str(key), "2048"], check=True, capture_output=True
)
subprocess.run(
    ["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)],
    check=True,
    capture_output=True,
)
config = {
    "type": "apk",
    "apk": {
        "baseurl": "https://example.com/alpine",
        "branches": ["v3.23"],
        "repositories": ["main"],
        "architectures": ["x86_64"],
        "signingKeys": {pub.name: pub.read_text()},
    },
}
for fmt in ["v2", "v3"]:
    config["apk"]["indexFormat"] = fmt
    out = d / apk.index_name(config)
    if fmt == "v2":
        subprocess.run(pre + ["index", "-o", str(out), str(package)], check=True)
        content = out.read_bytes()
        out.write_bytes(sign_v2(content, key, pub))
    else:
        subprocess.run(
            pre + ["mkndx", "--sign-key", str(key), "-o", str(out), str(package)],
            check=True,
        )
    print("TEST FORMAT", fmt, flush=True)
    print("validated", apk.validate(config, p / "repository"), flush=True)
    if fmt == "v2":
        # A valid package signature alone is insufficient: its identity must match
        # the signed index. Sign an index with an intentionally different identity.
        signed = out.read_bytes()
        with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as archive:
            text = archive.extractfile("APKINDEX").read().decode()
        text = "\n".join(
            "C:Q1AAAAAAAAAAAAAAAAAAAAAAAAAAA=" if line.startswith("C:") else line
            for line in text.split("\n")
        )
        stream = io.BytesIO()
        member = tarfile.TarInfo("APKINDEX")
        member.size = len(text.encode())
        with tarfile.open(fileobj=stream, mode="w") as archive:
            archive.addfile(member, io.BytesIO(text.encode()))
        out.write_bytes(sign_v2(gzip.compress(stream.getvalue()), key, pub))
        with apk.keys(config) as trusted:
            apk.records(out, "v2", "x86_64", trusted)  # Signature itself passes.
        try:
            apk.validate(config, p / "repository")
        except subprocess.CalledProcessError:
            print("SIGNED INDEX / PACKAGE IDENTITY MISMATCH REJECTED", flush=True)
        else:
            raise AssertionError("index identity mismatch accepted")
        out.write_bytes(signed)
    original = package.read_bytes()
    package.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    try:
        apk.validate(config, p / "repository")
    except subprocess.CalledProcessError:
        print("TAMPER REJECTED", flush=True)
    else:
        raise AssertionError("tamper accepted")
    package.write_bytes(original)

    # Verify sync never exposes unsigned metadata and refetches a corrupt cache.
    source = p / ("upstream-" + fmt)
    shutil.copytree(p / "repository", source)
    destination = p / ("mirror-" + fmt)
    destination.mkdir()

    def transfer(url, path, limit, expected=None, source=source):
        relative = url.removeprefix(config["apk"]["baseurl"] + "/")
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / relative, path)

    with patch.object(apk, "download", side_effect=transfer):
        apk.sync(config, destination, lambda *a, **kw: None)
    assert apk.validate(config, destination) == 1
    mirrored = destination / "v3.23" / "main" / "x86_64" / package.name
    mirrored.write_bytes(original[:-1] + bytes([original[-1] ^ 1]))
    with patch.object(apk, "download", side_effect=transfer):
        apk.sync(config, destination, lambda *a, **kw: None)
    assert mirrored.read_bytes() == original
    old_index = (destination / "v3.23" / "main" / "x86_64" / out.name).read_bytes()
    upstream = source / "v3.23" / "main" / "x86_64" / out.name
    upstream.write_bytes(b"not a signed index")
    try:
        with patch.object(apk, "download", side_effect=transfer):
            apk.sync(config, destination, lambda *a, **kw: None)
    except (ValueError, subprocess.CalledProcessError):
        pass
    else:
        raise AssertionError("unsigned index accepted")
    assert (
        destination / "v3.23" / "main" / "x86_64" / out.name
    ).read_bytes() == old_index
    print("SYNC, CACHE REPAIR AND FAILED-PUBLICATION CHECKS PASSED", fmt, flush=True)

    # A signed snapshot is reverified at replica activation, including APK payloads.
    primary = p / ("primary-" + fmt)
    primary.mkdir()
    shutil.copytree(destination, primary / "repository")
    generation = str(uuid.uuid4())
    replication.snapshot(primary, generation, config)
    snapshot = primary / ".replication" / generation

    class SnapshotClient:
        def authorized(self, repository, requested_generation, generation=generation):
            return requested_generation == generation

        def get(self, url, generation=generation, snapshot=snapshot):
            relative = url.split(generation + "/", 1)[1]
            return io.BytesIO((snapshot / relative).read_bytes())

    replica = p / ("replica-" + fmt)
    replica.mkdir()
    replica_config = {**config, "mode": "replica"}
    replication.receive(
        replica, generation, str(uuid.uuid4()), replica_config, SnapshotClient()
    )
    assert apk.validate(replica_config, replica / "repository") == 1
    print("SIGNED SNAPSHOT AND REPLICA ACTIVATION PASSED", fmt, flush=True)
