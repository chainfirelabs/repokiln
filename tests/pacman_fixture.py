"""Disposable signed Pacman fixture; private test keys stay in temporary directories."""

import base64
import hashlib
import io
import subprocess
import tarfile


def keypair(root):
    home = root / "gpg"
    home.mkdir(mode=0o700)
    subprocess.run(
        [
            "gpg",
            "--homedir",
            str(home),
            "--batch",
            "--passphrase",
            "",
            "--quick-generate-key",
            "Pacman Fixture <fixture@example.invalid>",
            "ed25519",
            "sign",
            "1d",
        ],
        check=True,
        capture_output=True,
    )
    public = subprocess.check_output(
        ["gpg", "--homedir", str(home), "--armor", "--export"],
        stderr=subprocess.DEVNULL,
    ).decode()
    fingerprint = next(
        line.split(":")[9]
        for line in subprocess.check_output(
            ["gpg", "--homedir", str(home), "--with-colons", "--list-keys"],
            stderr=subprocess.DEVNULL,
        )
        .decode()
        .splitlines()
        if line.startswith("fpr:")
    )
    return home, public, fingerprint


def sign(home, path):
    return subprocess.check_output(
        [
            "gpg",
            "--homedir",
            str(home),
            "--batch",
            "--yes",
            "--detach-sign",
            "--output",
            "-",
            str(path),
        ],
        stderr=subprocess.DEVNULL,
    )


def tar(path, entries):
    with tarfile.open(path, "w:gz") as archive:
        for name, data in entries.items():
            data = data.encode() if isinstance(data, str) else data
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))


def repository(
    root, home, version="1-1", embedded=True, signed=True, identity="fixture"
):
    folder = root / "core/os/x86_64"
    folder.mkdir(parents=True, exist_ok=True)
    filename = "fixture-" + version + "-x86_64.pkg.tar.gz"
    package = folder / filename
    tar(
        package,
        {
            ".PKGINFO": f"pkgname = {identity}\npkgbase = fixture\npkgver = {version}\npkgdesc = Pacman fixture\nurl = https://example.invalid\nbuilddate = 1700000000\npackager = Fixture\nsize = 7\narch = x86_64\nlicense = MIT\n",
            "usr/share/fixture": "fixture",
        },
    )
    signature = sign(home, package)
    (folder / (filename + ".sig")).write_bytes(signature)
    fields = {
        "FILENAME": filename,
        "NAME": "fixture",
        "VERSION": version,
        "ARCH": "x86_64",
        "CSIZE": str(package.stat().st_size),
        "ISIZE": "7",
        "SHA256SUM": hashlib.sha256(package.read_bytes()).hexdigest(),
        "DESC": "Pacman fixture",
    }
    if embedded:
        fields["PGPSIG"] = base64.b64encode(signature).decode()
    desc = "".join("%" + key + "%\n" + value + "\n\n" for key, value in fields.items())
    for suffix in [".db", ".files"]:
        path = folder / ("core" + suffix)
        entries = {"fixture-" + version + "/desc": desc}
        if suffix == ".files":
            entries["fixture-" + version + "/files"] = "%FILES%\nusr/share/fixture\n\n"
        tar(path, entries)
        if signed:
            path.with_name(path.name + ".sig").write_bytes(sign(home, path))
        else:
            path.with_name(path.name + ".sig").unlink(missing_ok=True)
    return package
