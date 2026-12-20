"""Preflight SQLite files without importing SQLite or opening sidecars.

Run header reads for a live database in a fresh interpreter. Closing even
an unrelated raw descriptor here could release a caller's SQLite locks.
"""

import json
import os
import stat
import sys


def header_result(path, *, ledger=False):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return {"ok": False, "code": "INVALID_INPUT"}
            raw = os.read(fd, 100)
            current = os.stat(path, follow_symlinks=False)
            if (current.st_dev, current.st_ino) != (info.st_dev, info.st_ino):
                return {"ok": False, "code": "IO_ERROR"}
        finally:
            os.close(fd)
        if ledger and not raw:
            return {"ok": False, "code": "UNSUPPORTED_VERSION"}
        if len(raw) != 100 or raw[:16] != b"SQLite format 3\x00":
            return {"ok": False, "code": "INTEGRITY_FAILURE"}
        if ledger:
            # Report only the immutable format fields. The caller checks the
            # expected application/version before SQLite can recover a journal.
            return {"ok": True, "device": info.st_dev, "inode": info.st_ino,
                    "application": int.from_bytes(raw[68:72], "big"),
                    "version": int.from_bytes(raw[60:64], "big"),
                    "delete": raw[18:20] == b"\x01\x01"}
        if raw[18:20] != b"\x01\x01":
            return {"ok": False, "code": "UNSUPPORTED_FORMAT"}
        return {"ok": True, "device": info.st_dev, "inode": info.st_ino}
    except FileNotFoundError:
        return {"ok": False, "code": "NOT_FOUND"}
    except OSError:
        return {"ok": False, "code": "IO_ERROR"}


def sidecar_error(path):
    # SQLite can discover a leftover WAL even when the main file's header is
    # DELETE, then create/update SHM while opening mode=ro. Inspect only names;
    # never open/close raw source or sidecar fds in the caller's process.
    for suffix in ("-wal", "-shm"):
        try:
            os.stat(str(path) + suffix, follow_symlinks=False)
        except FileNotFoundError:
            continue
        return "UNSUPPORTED_FORMAT", "Source has an unsupported SQLite WAL sidecar."
    # A DELETE journal can legitimately appear/disappear during a transaction.
    # Inspect only its directory entry, without opening it or freezing its
    # identity. Links or nonregular entries must not reach SQLite: they could
    # refer to another open database or an unsupported file type.
    try:
        journal = os.stat(str(path) + "-journal", follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(journal.st_mode) or journal.st_nlink != 1:
        return "INTEGRITY_FAILURE", "Source journal must be an ordinary single-link file."


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in ("--source-header", "--ledger-header"):
        raise SystemExit(2)
    result = header_result(sys.argv[2], ledger=sys.argv[1] == "--ledger-header")
    print(json.dumps(result, separators=(",", ":")))
