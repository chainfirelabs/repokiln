"""Build/sign a tiny RPM, then verify hosted metadata publication and rejection."""

import hashlib, os, subprocess, sys, tempfile, uuid
from pathlib import Path

sys.path.insert(0, "/usr/local/bin")
import hosted_repository as hosted


def run(args, **kwargs):
    result = subprocess.run(
        list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
    )
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace"))
    return result.stdout


with tempfile.TemporaryDirectory() as directory:
    root = Path(directory)
    keys = root / "keys"
    keys.mkdir(mode=0o700)
    env = {**os.environ, "GNUPGHOME": str(keys), "HOME": str(root)}
    (root / "rpmdb").mkdir()
    (root / ".rpmmacros").write_text(
        "%_dbpath " + str(root / "rpmdb") + "\n%_tmppath /tmp\n"
    )
    run(
        [
            "gpg",
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            "",
            "--quick-generate-key",
            "RPM fixture <fixture@example.com>",
            "rsa2048",
            "sign",
            "0",
        ],
        env=env,
    )
    build = root / "build"
    (build / "SPECS").mkdir(parents=True)
    spec = build / "SPECS/fixture.spec"
    spec.write_text("""Name: fixture
Version: 1
Release: 1
Summary: Hosted publication fixture
License: MIT
BuildArch: noarch
%description
Tiny signed fixture.
%install
mkdir -p %{buildroot}/usr/share/fixture
echo hello > %{buildroot}/usr/share/fixture/hello
%files
/usr/share/fixture/hello
""")
    run(["rpmbuild", "--define", "_topdir " + str(build), "-bb", spec], env=env)
    package = next((build / "RPMS").rglob("*.rpm"))
    unsigned = package.read_bytes()
    run(
        [
            "rpmsign",
            "--define",
            "_gpg_name RPM fixture",
            "--define",
            "__gpg /usr/bin/gpg",
            "--addsign",
            package,
        ],
        env=env,
    )
    signing = root / "signing"
    signing.mkdir()
    (signing / "private.key").write_bytes(
        run(["gpg", "--batch", "--armor", "--export-secret-keys"], env=env)
    )
    mirror = root / "mirror"
    (mirror / ".incoming").mkdir(parents=True)
    digest = hashlib.sha256(package.read_bytes()).hexdigest()
    (mirror / ".incoming" / (digest + ".rpm")).write_bytes(package.read_bytes())
    config = {
        "name": "rpm",
        "type": "rpm",
        "mode": "hosted",
        "rpm": {},
        "publishing": {"enabled": True},
        "retention": {"enabled": True, "days": 7},
    }
    hosted.publish(
        config,
        {"generation": str(uuid.uuid4()), "artifacts": [digest]},
        mirror,
        signing,
    )
    assert (mirror / "repository/repodata/repomd.xml.asc").exists()
    if os.environ.get("FIXTURE_OUTPUT"):
        __import__("shutil").copytree(
            mirror,
            Path(os.environ["FIXTURE_OUTPUT"]),
            dirs_exist_ok=True,
            symlinks=True,
        )
    before = os.readlink(mirror / "repository")
    bad = hashlib.sha256(unsigned).hexdigest()
    (mirror / ".incoming" / (bad + ".rpm")).write_bytes(unsigned)
    try:
        hosted.publish(
            config,
            {"generation": str(uuid.uuid4()), "artifacts": [bad]},
            mirror,
            signing,
        )
    except ValueError:
        pass
    else:
        raise AssertionError("Unsigned RPM must be rejected")
    assert os.readlink(mirror / "repository") == before
    print(
        "SIGNED RPM PUBLISHING, SIGNED METADATA AND UNSIGNED-PACKAGE REJECTION PASSED"
    )
