"""Isolated real package-manager client; never installs onto the host."""

from pathlib import Path
import os
import subprocess

root = Path("/client")
root.mkdir(exist_ok=True)
username = os.environ["READ_USERNAME"]
secret = os.environ["READ_SECRET"]
kind = os.environ.get("PACKAGE_KIND", "apt")


def run(args, **kwargs):
    result = subprocess.run(
        list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kwargs
    )
    if result.returncode:
        text = result.stdout.decode(errors="replace").replace(secret, "[REDACTED]")
        raise RuntimeError(text)
    return result.stdout


if kind == "apt":
    run(
        [
            "gpg",
            "--batch",
            "--yes",
            "--dearmor",
            "--output",
            root / "keyring.gpg",
            "/public.asc",
        ]
    )
    (root / "lists/partial").mkdir(parents=True, exist_ok=True)
    (root / "cache/archives/partial").mkdir(parents=True, exist_ok=True)
    (root / "auth.conf").write_text(
        "machine https://repository:8080\nlogin "
        + username
        + "\npassword "
        + secret
        + "\n"
    )
    (root / "auth.conf").chmod(0o600)
    (root / "status").touch()
    (root / "sources.list").write_text(
        "deb [signed-by=/client/keyring.gpg] https://repository:8080 trixie main\n"
    )
    options = [
        "-o",
        "Dir::Etc::sourcelist=/client/sources.list",
        "-o",
        "Dir::Etc::sourceparts=-",
        "-o",
        "Dir::Etc::netrc=/client/auth.conf",
        "-o",
        "Dir::Etc::netrcparts=-",
        "-o",
        "Dir::State::lists=/client/lists",
        "-o",
        "Dir::State::status=/client/status",
        "-o",
        "Dir::Cache=/client/cache",
        "-o",
        "Acquire::https::CaInfo=/ca.pem",
    ]
    run(["apt-get", *options, "update"])
    run(["apt-get", *options, "download", "fixture"], cwd=root)
    target = root / "installed"
    (target / "var/lib/dpkg").mkdir(parents=True)
    (target / "var/lib/dpkg/status").touch()
    package = next(root.glob("fixture_*.deb"))
    run(["dpkg", "--force-not-root", "--root=" + str(target), "-i", package])
    assert (target / "usr/share/fixture/version").read_text() == "1"
    print(
        "REAL APT HTTPS AUTHENTICATED UPDATE, SIGNED DOWNLOAD AND ISOLATED DPKG INSTALL PASSED"
    )
else:
    (root / "rpmdb").mkdir(exist_ok=True)
    Path("/tmp/.rpmmacros").write_text("%_dbpath /client/rpmdb\n")
    run(["rpmkeys", "--dbpath", root / "rpmdb", "--import", "/public.asc"])
    (root / "upstream.repo").write_text(
        "[upstream]\nname=Hosted fixture\nbaseurl=https://repository:8080\nenabled=1\ngpgcheck=1\nrepo_gpgcheck=1\ngpgkey=file:///public.asc\nsslverify=1\nsslcacert=/ca.pem\nusername="
        + username
        + "\npassword="
        + secret
        + "\n"
    )
    (root / "upstream.repo").chmod(0o600)
    run(
        [
            "dnf",
            "-y",
            "-c",
            root / "upstream.repo",
            "--releasever=1",
            "--setopt=reposdir=/tmp/no-repos",
            "--setopt=cachedir=/client/cache",
            "--setopt=persistdir=/client/state",
            "--setopt=logdir=/client",
            "--disableplugin=*",
            "--enableplugin=repokiln",
            "repokiln",
            "--repoid=upstream",
            "--download-metadata",
            "--norepopath",
            "--download-path=/client/packages",
        ]
    )
    assert list((root / "packages").rglob("*.rpm"))
    print(
        "REAL DNF HTTPS AUTHENTICATED SYNC WITH PACKAGE AND REPOSITORY SIGNATURE CHECKS PASSED"
    )
