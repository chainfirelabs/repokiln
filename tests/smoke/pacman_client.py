"""Native Pacman acceptance test against a verified, disposable mirrored fixture.
Run from the repo root with Python, GnuPG and Docker installed:
  python3 tests/smoke/pacman_client.py
No host packages are installed. Docker uses the official archlinux:base image.
"""

import functools
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "worker"), str(ROOT / "tests")]
import pacman_repository as pacman
from pacman_fixture import keypair, repository


class Quiet(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


with tempfile.TemporaryDirectory(prefix="pacman-client-") as temporary:
    root = Path(temporary)
    home, public, fingerprint = keypair(root)
    upstream = root / "upstream"
    repository(upstream, home)
    target = root / "mirror"
    target.mkdir()
    key = root / "public.asc"
    key.write_text(public)
    config = {
        "type": "pacman",
        "pacman": {
            "baseurl": "https://fixture.invalid",
            "repositories": ["core"],
            "architectures": ["x86_64"],
            "includeFiles": True,
            "signingKeys": public,
            "requireDatabaseSignature": True,
        },
    }

    def download(url, path, limit, expected=None):
        source = upstream / url.removeprefix("https://fixture.invalid/")
        if not source.is_file():
            raise HTTPError(url, 404, "Missing", {}, None)
        path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, path)

    with patch.object(pacman.apk_repository, "download", side_effect=download):
        pacman.sync(config, target, lambda *a, **kw: None)
    assert pacman.validate(config, target) == 1
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(Quiet, directory=str(target))
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    script = f"""mkdir -p /tmp/keys /tmp/db /tmp/cache
pacman-key --gpgdir /tmp/keys --init
pacman-key --gpgdir /tmp/keys --add /public.asc
pacman-key --gpgdir /tmp/keys --lsign-key {fingerprint}
cat > /tmp/client.conf <<'EOF'
[options]
Architecture = x86_64
SigLevel = Required DatabaseOptional
GPGDir = /tmp/keys
DBPath = /tmp/db/
CacheDir = /tmp/cache/
LogFile = /tmp/pacman.log
[core]
Server = http://127.0.0.1:{port}/$repo/os/$arch
EOF
pacman --config /tmp/client.conf --noconfirm -Syyw fixture
test -s /tmp/cache/fixture-1-1-x86_64.pkg.tar.gz
pacman --config /tmp/client.conf -Fyy
"""
    try:
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "--network",
                "host",
                "-v",
                str(key) + ":/public.asc:ro",
                "archlinux:base",
                "bash",
                "-ec",
                script,
            ],
            check=True,
        )
        print(
            "NATIVE PACMAN SIGNED DATABASE/PACKAGE DOWNLOAD AND FILE DATABASE SYNC PASSED"
        )
    finally:
        server.shutdown()
        thread.join()
        server.server_close()
