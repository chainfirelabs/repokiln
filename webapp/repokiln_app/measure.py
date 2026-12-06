"""Read-only bounded scans; inode accounting avoids shared-hardlink double counts."""

import argparse
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import stat
import time


def measure(root, mode="usage", budget=240):
    started = time.monotonic()
    root = Path(root)
    result = {
        "version": 1,
        "mode": mode,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": "complete",
        "scope": "client-visible-filesystem",
        "consistency": "approximate",
    }

    def lock_state():
        path = root / ".repo-sync.lock"
        if not path.exists():
            return None, False
        if path.is_symlink():
            raise OSError("Unsafe lock")
        stamp = path.stat().st_mtime_ns
        with path.open("rb") as stream:
            try:
                fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(stream, fcntl.LOCK_UN)
                return stamp, False
            except BlockingIOError:
                return stamp, True

    try:
        values = os.statvfs(root)
        total = values.f_blocks * values.f_frsize
        free = values.f_bfree * values.f_frsize
        available = values.f_bavail * values.f_frsize
        if total <= 0 or not 0 <= available <= free <= total:
            raise OSError("Invalid filesystem statistics")
        result["capacity"] = {
            "total": total,
            "free": free,
            "available": available,
            "used": total - free,
            "reserved_free": free - available,
            "inodes_total": values.f_files or None,
            "inodes_free": values.f_ffree or None,
        }
        if mode == "usage":
            initial, active = lock_state()
            published = root / "repository"
            if published.is_symlink():
                resolved = published.resolve(strict=True)
                if (root / ".generations").is_symlink() or resolved.parent != (
                    root / ".generations"
                ).resolve():
                    raise OSError("Published directory escapes repository")
                published = resolved
            if not published.is_dir():
                raise OSError("Repository unavailable")
            device = root.stat().st_dev
            seen = set()
            sections = {}

            def account(scope, section):
                summary = {
                    "allocated_bytes": 0,
                    "apparent_bytes": 0,
                    "files": 0,
                    "shared_hardlink_bytes": 0,
                }
                local = set()

                def add(info):
                    identity = (info.st_dev, info.st_ino)
                    if (
                        info.st_dev != device
                        or identity in local
                        or not (
                            stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)
                        )
                    ):
                        return
                    local.add(identity)
                    if stat.S_ISREG(info.st_mode):
                        summary["files"] += 1
                        summary["apparent_bytes"] += info.st_size
                    allocated = info.st_blocks * 512
                    if identity in seen:
                        summary["shared_hardlink_bytes"] += allocated
                    else:
                        seen.add(identity)
                        summary["allocated_bytes"] += allocated

                if scope.is_symlink():
                    raise OSError("Unsafe measurement directory")
                if scope.is_file():
                    add(scope.stat())
                    sections[section] = summary
                    return

                def failure(error):
                    raise error

                for directory, dirs, files, fd in os.fwalk(
                    scope, follow_symlinks=False, onerror=failure
                ):
                    if time.monotonic() - started > budget:
                        raise TimeoutError()
                    add(os.fstat(fd))
                    dirs[:] = [
                        name
                        for name in dirs
                        if (
                            lambda info: (
                                info.st_dev == device and not stat.S_ISLNK(info.st_mode)
                            )
                        )(os.stat(name, dir_fd=fd, follow_symlinks=False))
                    ]
                    for name in files:
                        if time.monotonic() - started > budget:
                            raise TimeoutError()
                        add(os.stat(name, dir_fd=fd, follow_symlinks=False))
                sections[section] = summary

            account(published, "published")
            for name, key in (
                (".incoming", "staging"),
                (".log-spool", "spool"),
                (".generations", "retained_generations"),
                (".replication", "replication_snapshots"),
            ):
                if (root / name).exists():
                    account(root / name, key)
            # Only owned roots are scanned: a legacy export root can contain other repos.
            pending_files, pending_bytes, oldest = 0, 0, None
            retention_status = "available"
            for state_name in (".repo-retention.json", ".hosted-retention.json"):
                state = root / state_name
                if not state.exists():
                    continue
                try:
                    if state.is_symlink() or state.stat().st_size > 8 * 1024 * 1024:
                        raise ValueError("Unsafe retention state")
                    records = json.loads(state.read_text())["pending"].values()
                    for record in records:
                        size, since = record["fingerprint"][1], record["since"]
                        if (
                            not isinstance(size, int)
                            or size < 0
                            or not isinstance(since, (int, float))
                            or since < 0
                        ):
                            raise ValueError("Invalid retention state")
                        pending_files += 1
                        pending_bytes += size
                        oldest = since if oldest is None else min(oldest, since)
                except (OSError, ValueError, KeyError, TypeError, IndexError):
                    retention_status = "unavailable"
            result["retention"] = {
                "status": retention_status,
                "pending_files": pending_files
                if retention_status == "available"
                else None,
                "pending_apparent_bytes": pending_bytes
                if retention_status == "available"
                else None,
                "oldest_unreferenced_at": oldest
                if retention_status == "available"
                else None,
            }
            result.update(sections)
            result["attributable_allocated_bytes"] = sum(
                value["allocated_bytes"] for value in sections.values()
            )
            final, still_active = lock_state()
            result["active_sync"] = active or still_active
            result["changed_during_scan"] = initial != final or active or still_active
    except (OSError, TimeoutError):
        result["status"] = "unavailable"
        result["error"] = (
            "Filesystem inaccessible, changed unexpectedly, or scan budget exhausted"
        )
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("capacity", "usage"), default="usage")
    parser.add_argument("--root", default="/mirror")
    args = parser.parse_args()
    print(
        "REPOKILN_STORAGE " + json.dumps(measure(Path(args.root), args.mode)),
        flush=True,
    )
