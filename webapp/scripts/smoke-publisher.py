import hashlib, json, os, subprocess, sys, tempfile, uuid
from pathlib import Path

sys.path.insert(0, "/usr/local/bin")
import hosted_repository as hosted


def run(args, **kwargs):
    r = subprocess.run(
        list(map(str, args)), stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs
    )
    if r.returncode:
        raise RuntimeError(
            "Fixture command failed: " + r.stderr.decode(errors="replace")
        )
    return r.stdout


with tempfile.TemporaryDirectory() as directory:
    base = Path(directory)
    root = base / "mirror"
    root.mkdir()
    (root / ".incoming").mkdir()
    gnupg = base / "keys"
    gnupg.mkdir(mode=0o700)
    env = {**os.environ, "GNUPGHOME": str(gnupg)}
    run(
        [
            "gpg",
            "--batch",
            "--pinentry-mode",
            "loopback",
            "--passphrase",
            "",
            "--quick-generate-key",
            "repokiln fixture <fixture@example.com>",
            "ed25519",
            "sign",
            "0",
        ],
        env=env,
    )
    signing = base / "signing"
    signing.mkdir()
    (signing / "private.key").write_bytes(
        run(["gpg", "--batch", "--armor", "--export-secret-keys"], env=env)
    )
    config = {
        "name": "hosted",
        "mode": "hosted",
        "type": "apt",
        "publishing": {"enabled": True},
        "retention": {"enabled": True, "days": 1},
        "apt": {
            "suites": ["trixie"],
            "components": ["main"],
            "architectures": ["amd64"],
            "source": False,
        },
    }

    def artifact(version):
        pkg = base / ("pkg" + version)
        (pkg / "DEBIAN").mkdir(parents=True)
        (pkg / "DEBIAN/control").write_text(
            "Package: fixture\nVersion: "
            + version
            + "\nArchitecture: amd64\nMaintainer: Fixture <fixture@example.com>\nDescription: Fixture\n"
        )
        (pkg / "usr/share/fixture").mkdir(parents=True)
        (pkg / "usr/share/fixture/version").write_text(version)
        output = base / (version + ".deb")
        run(["dpkg-deb", "--build", pkg, output])
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        (root / ".incoming" / (digest + ".deb")).write_bytes(output.read_bytes())
        assert hosted.inspect_package(output, "apt")["name"] == "fixture"
        return digest

    first = artifact("1")
    second = artifact("2")

    def publish(hashes):
        manifest = {
            "generation": str(uuid.uuid4()),
            "artifacts": hashes,
            "known": [first, second],
        }
        hosted.publish(config, manifest, root, signing)
        return manifest

    manifest = publish([first])
    hosted.publish(config, manifest, root, signing)
    assert (root / "repository").is_symlink()
    assert (root / "repository/pool" / first[:2] / (first + ".deb")).exists()
    publish([second])
    assert (root / "repository/pool" / first[:2] / (first + ".deb")).exists()
    for name in (
        ".hosted-retention.json",
        ".hosted-staging-retention.json",
        ".hosted-index-retention.json",
    ):
        state = root / name
        data = json.loads(state.read_text())
        for record in data["pending"].values():
            record["since"] -= 172801
        state.write_text(json.dumps(data))
    publish([second])
    assert not (root / "repository/pool" / first[:2] / (first + ".deb")).exists()
    assert not (root / ".incoming" / (first + ".deb")).exists()
    restore = {
        "generation": str(uuid.uuid4()),
        "restore_generation": manifest["generation"],
        "artifacts": [first],
        "known": [first, second],
    }
    hosted.publish(config, restore, root, signing)
    assert (root / "repository/pool" / first[:2] / (first + ".deb")).exists()
    if os.environ.get("FIXTURE_OUTPUT"):
        __import__("shutil").copytree(
            root, Path(os.environ["FIXTURE_OUTPUT"]), dirs_exist_ok=True, symlinks=True
        )
    before = os.readlink(root / "repository")
    (signing / "private.key").write_text("invalid key")
    try:
        publish([second])
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("Bad key must fail")
    assert os.readlink(root / "repository") == before
    print("SIGNED HOSTED APT PUBLICATION, RETENTION AND FAILED-PROMOTION SAFETY PASSED")
