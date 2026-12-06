"""Bounded redacted log transport. Chunks are immutable and checksummed."""

import atexit
import fcntl
import hashlib
import hmac
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
import zlib
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit


def atomic(path, data):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, delete=False, prefix=".write-"
    ) as stream:
        temporary = Path(stream.name)
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


@contextmanager
def quota(root):
    """Shared ledger; reconcile external removals/crash reservations periodically."""
    lockfile, statefile = root / ".quota.lock", root / ".quota.json"
    fd = os.open(lockfile, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if statefile.is_symlink():
            raise OSError("Unsafe spool quota state")
        try:
            if statefile.exists() and statefile.stat().st_size > 4096:
                raise OSError("Spool quota state too large")
            state = json.loads(statefile.read_text()) if statefile.exists() else {}
        except (ValueError, TypeError) as error:
            raise OSError("Invalid spool quota state") from error
        if not isinstance(state, dict):
            raise OSError("Invalid spool quota state")
        timestamp = time.time()
        if not state or abs(timestamp - state.get("reconciled", 0)) >= 30:
            state = {
                "used": sum(
                    p.stat().st_size for p in root.glob("*/*.z") if not p.is_symlink()
                ),
                "reconciled": timestamp,
            }
        if not isinstance(state.get("used"), int) or state["used"] < 0:
            raise OSError("Invalid spool quota state")
        yield state, statefile
        atomic(statefile, json.dumps(state).encode())


class Writer:
    def __init__(self, stream, root, redact, limit):
        self.stream, self.root, self.redact, self.limit = stream, root, redact, limit
        self.buffer = ""
        self.sequence = 0
        self.last_flush = time.monotonic()
        self.closed = False
        self.error = False
        self.truncated = False
        if root.parent.is_symlink() or root.is_symlink():
            raise ValueError("Unsafe log spool")
        root.mkdir(parents=True, exist_ok=True)
        self.pending_line = ""
        self.lock = threading.RLock()
        self.stopped = threading.Event()
        self.status(False)
        threading.Thread(target=self.background, daemon=True).start()

    def status(self, complete):
        try:
            atomic(
                self.root / "status.json",
                json.dumps(
                    {
                        "version": 1,
                        "last_sequence": self.sequence,
                        "complete": complete and not self.error and not self.truncated,
                        "error": self.error or self.truncated,
                        "updated_at": datetime.now(timezone.utc).isoformat(),
                        "job_uid": os.environ.get("REPOKILN_JOB_UID"),
                        "job_name": os.environ.get("REPOKILN_JOB_NAME"),
                    }
                ).encode(),
            )
        except OSError:
            self.error = True

    def background(self):
        while not self.stopped.wait(2):
            self.persist()

    def write(self, text):
        with self.lock:
            return self.write_locked(text)

    def write_locked(self, text):
        if self.closed:
            return len(text)
        self.pending_line += text
        while "\n" in self.pending_line:
            line, self.pending_line = self.pending_line.split("\n", 1)
            if getattr(self, "discard_line", False) or len(line) > 262144:
                self.truncated = True
                line = "[REDACTED: oversized incomplete log line]"
                self.discard_line = False
            clean = self.redact(line) + "\n"
            self.stream.write(clean)
            if not self.error:
                self.buffer += datetime.now(timezone.utc).isoformat() + " " + clean
        if len(self.pending_line) > 262144:
            self.pending_line = ""
            self.discard_line = True
            self.truncated = True
        if len(self.buffer) > 65536 or time.monotonic() - self.last_flush > 2:
            self.persist()
        return len(text)

    def persist(self):
        with self.lock:
            self.persist_locked()

    def persist_locked(self):
        if not self.buffer or self.error:
            return
        try:
            data = self.buffer[:65536].encode()
            payload = {
                "sequence": self.sequence + 1,
                "sha256": hashlib.sha256(data).hexdigest(),
                "content": data.decode(),
            }
            compressed = zlib.compress(json.dumps(payload).encode())
            with quota(self.root.parent) as (state, statefile):
                if state["used"] + len(compressed) > self.limit:
                    raise OSError("Spool limit reached")
                state["used"] += len(compressed)
                # Reserve before writing; crashes can only overestimate quota.
                atomic(statefile, json.dumps(state).encode())
                self.sequence += 1
                atomic(self.root / f"{self.sequence:08d}.z", compressed)
            self.buffer = self.buffer[65536:]
            self.last_flush = time.monotonic()
            self.status(False)
        except OSError:
            self.error = True
            self.status(False)
            self.stream.write(
                "Log spool unavailable or full; sync continues with incomplete archival\n"
            )

    def flush(self):
        self.stream.flush()
        if time.monotonic() - self.last_flush > 2:
            self.persist()

    def close(self):
        with self.lock:
            self.stopped.set()
            self.close_locked()

    def close_locked(self):
        if self.closed:
            return
        if self.pending_line:
            self.stream.write(self.redact(self.pending_line))
            self.buffer += (
                datetime.now(timezone.utc).isoformat()
                + " "
                + self.redact(self.pending_line)
                + "\n"
            )
            self.pending_line = ""
        while self.buffer and not self.error:
            self.persist()
        self.closed = True
        self.status(True)

    def isatty(self):
        return False


def install(redact):
    base = os.environ.get("REPOKILN_LOG_SPOOL")
    pod = os.environ.get("REPOKILN_POD_UID")
    if not base or not pod:
        return
    pod = str(uuid.UUID(pod))
    root = Path(base) / pod
    try:
        writer = Writer(
            sys.stdout,
            root,
            redact,
            int(os.environ.get("REPOKILN_SPOOL_MAX_BYTES", "268435456")),
        )
    except OSError:
        print(
            "Log spool unavailable; sync continues with incomplete archival", flush=True
        )
        return

    class ErrorStream:
        def write(self, value):
            return writer.write(value)

        def flush(self):
            writer.flush()

    sys.stdout = writer
    sys.stderr = ErrorStream()
    atexit.register(writer.close)


def read_chunk(path):
    if path.is_symlink() or path.stat().st_size > 1048576:
        raise ValueError("Invalid spool chunk")
    compressed = path.read_bytes()
    decoder = zlib.decompressobj()
    data = decoder.decompress(compressed, 1048577)
    if len(data) > 1048576 or not decoder.eof:
        raise ValueError("Invalid spool compression")
    value = json.loads(data)
    if not hmac.compare_digest(
        hashlib.sha256(value["content"].encode()).hexdigest(), value["sha256"]
    ):
        raise ValueError("Spool checksum mismatch")
    return value


def serve(root=Path("/spool"), token_file=Path("/auth/token")):
    token = token_file.read_text().strip()
    if not re.fullmatch("[A-Za-z0-9_-]{32,128}", token):
        raise ValueError("Invalid spool reader token")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if self.path == "/healthz":
                self.send_response(200)
                self.end_headers()
                return
            if not hmac.compare_digest(
                self.headers.get("X-repokiln-Caller", ""), token
            ):
                self.send_response(403)
                self.end_headers()
                return
            try:
                parsed = urlsplit(self.path)
                if parsed.path == "/inventory":
                    items = []
                    for folder in sorted(root.iterdir()):
                        if folder.is_symlink() or not re.fullmatch(
                            "[0-9a-f-]{36}", folder.name
                        ):
                            continue
                        try:
                            value = json.loads((folder / "status.json").read_text())
                            items.append({"pod_uid": folder.name, "status": value})
                        except (OSError, ValueError):
                            continue
                        if len(items) >= 1000:
                            break
                    data = json.dumps({"items": items}).encode()
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                match = re.fullmatch("/pods/([0-9a-f-]{36})", parsed.path)
                if not match:
                    raise ValueError()
                pod = str(uuid.UUID(match[1]))
                folder = root / pod
                if folder.is_symlink():
                    raise ValueError()
                after = int(parse_qs(parsed.query).get("after", ["0"])[0])
                if after < 0:
                    raise ValueError()
                status = json.loads((folder / "status.json").read_text())
                chunks = []
                for path in sorted(folder.glob("*.z")):
                    if int(path.stem) > after:
                        chunks.append(read_chunk(path))
                    if len(chunks) >= 8:
                        break
                data = json.dumps({"status": status, "chunks": chunks}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            except FileNotFoundError:
                self.send_response(404)
                self.end_headers()
            except (ValueError, OSError, zlib.error):
                self.send_response(503)
                self.end_headers()

    ThreadingHTTPServer(("0.0.0.0", 8084), Handler).serve_forever()


def cleanup(root, ack):
    pod = str(uuid.UUID(ack["pod_uid"]))
    folder = root / pod
    if folder.is_symlink() or root.is_symlink():
        raise ValueError("Unsafe spool cleanup")
    for sequence, digest in ack["receipts"].items():
        sequence = int(sequence)
        if sequence < 1:
            raise ValueError("Invalid receipt")
        path = folder / (f"{sequence:08d}.z")
        if not path.exists():
            continue
        value = read_chunk(path)
        if not hmac.compare_digest(value["sha256"], digest):
            raise ValueError("Spool acknowledgement mismatch")
        with quota(root) as (state, _):
            try:
                size = path.stat().st_size
                path.unlink()
            except FileNotFoundError:
                continue
            state["used"] = max(0, state["used"] - size)
    if folder.exists() and not list(folder.glob("*.z")):
        (folder / "status.json").unlink(missing_ok=True)
        try:
            folder.rmdir()
        except OSError:
            pass
