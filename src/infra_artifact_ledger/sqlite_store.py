"""SQLite persistence boundary, deliberately independent of consumer domains.

All SQL passes through ``execute`` and transaction boundaries through the
named methods. These ordinary internal boundaries also let the test suite
exercise failures without adding any environment-controlled product hooks.
"""

import json
import os
from contextlib import ExitStack, contextmanager
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from functools import lru_cache
from typing import NamedTuple

from .errors import LedgerError
from ._checkpoints import checkpoint
from ._publication import link_file, owned
from ._sqlite_header import sidecar_error
from .fingerprint import canonical_bytes
from .records import KINDS, PROFILE, empty_metadata
from .validation import MAX_JSON, parse_json


SCHEMA_VERSION = 1
APPLICATION_ID = 0x49414C31

_SCHEMA = (
    "CREATE TABLE ledger_format (version INTEGER NOT NULL, profile TEXT NOT NULL)",
    "CREATE TABLE records (id TEXT PRIMARY KEY, kind TEXT NOT NULL, data TEXT NOT NULL)",
    "CREATE INDEX records_kind ON records(kind, id)",
    "CREATE TABLE payloads (blob_ref TEXT PRIMARY KEY REFERENCES records(id), data BLOB NOT NULL)",
    "CREATE TABLE operations (scope TEXT NOT NULL, kind TEXT NOT NULL, key TEXT NOT NULL, "
    "data TEXT NOT NULL, result_ref TEXT NOT NULL REFERENCES records(id), "
    "PRIMARY KEY(scope, kind, key))",
    "CREATE TABLE refs (source_id TEXT NOT NULL REFERENCES records(id), field TEXT NOT NULL, "
    "target_id TEXT NOT NULL REFERENCES records(id), PRIMARY KEY(source_id,field,target_id))",
    "CREATE INDEX refs_target ON refs(target_id, field)",
)


def _layout(connection):
    return tuple(connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"
    ))


def _close_after_failure(connection, error):
    try:
        connection.close()
    except BaseException:
        BaseException.add_note(error, "SQLite connection cleanup also failed.")


@contextmanager
def _staged_database(parent):
    # Only remove the file we created. Recursive cleanup could delete a
    # replacement or unexpected recovery files after a failed build.
    directory = Path(tempfile.mkdtemp(prefix=".artifact-ledger-init-", dir=parent))
    staged = directory / "ledger.sqlite"
    identity = primary = None
    try:
        with ExitStack() as pins:
            fd = os.open(staged, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with owned(fd, os.close):
                identity = os.fstat(fd)
                # Keep a path-only reference. Closing a regular raw descriptor
                # after publication could release another SQLite handle's locks.
                pin = pins.enter_context(owned(os.open(f"/proc/self/fd/{fd}", os.O_PATH), os.close))
            yield staged, identity, pin
    except BaseException as error:
        primary = error
        raise
    finally:
        try:
            if identity is not None:
                _same_file(staged, identity)
                staged.unlink()
            directory.rmdir()
        except BaseException:
            if primary is None:
                raise
            BaseException.add_note(primary, "Private initialization directory cleanup also failed.")


@lru_cache(maxsize=1)
def _expected_layout():
    # Use this SQLite build's own representation, including automatic indexes,
    # to avoid hard-coding differences between supported SQLite versions.
    connection = sqlite3.connect(":memory:")
    try:
        for statement in _SCHEMA:
            connection.execute(statement)
        result = _layout(connection)
    except BaseException as error:
        _close_after_failure(connection, error)
        raise
    else:
        connection.close()
    return result


def _fsync_directory(fd):
    os.fsync(fd)


def _same_file(path, expected):
    current = path.stat(follow_symlinks=False)
    if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
        raise LedgerError("IO_ERROR", "The database path no longer identifies the original file.")


def _check_sidecars(path):
    failure = sidecar_error(path)
    if failure:
        code, message = failure
        raise LedgerError("UNSUPPORTED_PROFILE" if code == "UNSUPPORTED_FORMAT" else code, message)


class DatabaseSelection(NamedTuple):
    """One caller path, resolved database and actual SQLite journal directory."""

    requested: Path
    target: Path
    identity: os.stat_result
    directory: os.stat_result

    @classmethod
    def capture(cls, requested, target):
        directory = target.parent.stat()
        return cls(requested, target, target.lstat(), directory)

    def check(self):
        # A new directory at the same name can contain a hard link to the
        # original database and a different set of recovery files.
        try:
            if self.requested.resolve(strict=True) != self.target:
                raise OSError("The database path now resolves to another location.")
        except RuntimeError as error:
            raise OSError("Cannot resolve the database path.") from error
        if not os.path.samestat(self.target.parent.stat(), self.directory):
            raise OSError("The database directory changed.")
        if not os.path.samestat(self.target.lstat(), self.identity):
            raise OSError("The database file changed.")

    def check_binding(self):
        self.check()
        _check_sidecars(self.target)


def _preflight(path, expected):
    # Even a read-only PRAGMA can start SQLite recovery. A separate process
    # reads just the header without disturbing other handles' POSIX locks.
    if not sys.executable:
        raise OSError("No interpreter for database header inspection.")
    try:
        result = subprocess.run(
            [sys.executable, "-ISB", Path(__file__).with_name("_sqlite_header.py"),
             "--ledger-header", path], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, check=True, timeout=5)
        header = json.loads(result.stdout)
    except (subprocess.SubprocessError, ValueError) as error:
        raise OSError("Database header inspection failed.") from error
    if not isinstance(header, dict):
        raise OSError("Invalid database inspection result.")
    if header.get("ok") is False and header.get("code") in (
            "IO_ERROR", "INVALID_INPUT", "NOT_FOUND", "INTEGRITY_FAILURE", "UNSUPPORTED_VERSION"):
        raise LedgerError(header["code"], "Cannot read the existing Ledger header.")
    if (header.get("ok") is not True or type(header.get("delete")) is not bool
            or not all(type(header.get(key)) is int for key in ("device", "inode", "application", "version"))):
        raise OSError("Incomplete database inspection result.")
    if (header["device"], header["inode"]) != (expected.st_dev, expected.st_ino):
        raise OSError("Database changed during header inspection.")
    if header["application"] != APPLICATION_ID or header["version"] != SCHEMA_VERSION:
        raise LedgerError("UNSUPPORTED_VERSION", "Unknown or incompatible local Ledger format.")
    if not header["delete"]:
        raise LedgerError("UNSUPPORTED_PROFILE", "Only the SQLite DELETE journal profile is supported.")


def _require_new_target(target):
    # Existing SQLite recovery files also occupy this name. Opening a newly
    # created main file beside an old hot journal could consume or remove that
    # unrelated recovery evidence. This initializer does not perform recovery.
    for candidate in (target, *(Path(str(target) + suffix) for suffix in ("-journal", "-wal", "-shm"))):
        # Only a missing entry establishes that the name is available.
        # lexists() would also suppress I/O and permission errors.
        try:
            os.lstat(candidate)
        except FileNotFoundError:
            continue
        raise LedgerError("IDENTITY_CONFLICT", "Database target or SQLite sidecar already exists; it will not be overwritten.")


def reference_rows(kind, record):
    """Derive query indexes from immutable record text, with no second truth."""
    source = record[KINDS[kind][1]]
    targets = []
    if kind == "version":
        targets.extend((("artifact_id", record["artifact_id"]),
                        ("content_root_ref", record["content_root_ref"])))
        targets.extend((f"parent_version_refs.{i}", ref)
                       for i, ref in enumerate(record["parent_version_refs"]))
    elif kind == "content_root":
        field = "blob_ref" if record["kind"] == "blob" else "manifest_ref"
        targets.append((field, record[field]))
    elif kind == "manifest":
        targets.extend((f"entries.{i}", entry["blob_ref"])
                       for i, entry in enumerate(record["entries"]))
    elif kind == "provenance_link":
        targets.append(("subject_version_ref", record["subject_version_ref"]))
        if record["object"]["kind"] == "artifact_version":
            targets.append(("object.ref", record["object"]["ref"]))
    elif kind == "import_receipt":
        targets.extend((f"imported_artifact_refs.{i}", ref)
                       for i, ref in enumerate(record["imported_artifact_refs"]))
    return [(source, field, target) for field, target in targets]


def _path(path):
    try:
        value = os.fspath(path)
        if not isinstance(value, str) or not value or "\x00" in value:
            raise ValueError("invalid path")
        # Match the CLI's host-path boundary before existence checks or
        # initialization can turn an unencodable name into an unrelated error.
        os.fsencode(value)
        return Path(value).absolute()
    except (TypeError, ValueError, UnicodeError) as error:
        raise LedgerError("INVALID_INPUT", "Database path must be a valid local path.") from error


def _sql_text(raw):
    # SQLite permits ill-formed UTF-8 in TEXT. Decode at the connection boundary
    # so its Python adapter cannot turn known corrupt text into a generic I/O
    # error before our record validation gets to see it.
    try:
        return raw.decode("utf-8", errors="strict")
    except UnicodeError as error:
        raise LedgerError("INTEGRITY_FAILURE", "Stored SQL text is not valid UTF-8.") from error


# These are the complete inputs to metadata(), including the lookup columns.
# Keep the queries identical for the initial read and subsequent comparisons.
_RECORD_ROWS = "SELECT id,kind,data FROM records ORDER BY id"
_OPERATION_ROWS = "SELECT scope,kind,key,result_ref,data FROM operations"


# CPython's native TEXT decoder reports malformed UTF-8 as an adapter
# OperationalError, without a SQLite result code. Keep the explicit codec
# on other runtimes, and when the caller has supplied a row factory.
def _comparison_decoder(connection):
    if (sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 12)
            and type(connection) is sqlite3.Connection and connection.row_factory is None):
        return str
    return bytes.decode


def _native_text_failure(error, rows):
    # Only CPython's adapter error has this prefix and no SQLite result
    # code. Do not include the message in the diagnosis: it quotes the data.
    return (type(rows) is sqlite3.Cursor and rows.row_factory is None
            and not hasattr(error, "sqlite_errorcode")
            and str(error).startswith("Could not decode to UTF-8 column '"))


class MetadataSample:
    """Capture immutable SQL values during one full validation, never payloads."""

    # Bound container count and text separately. Compact columns can use
    # more characters without increasing the former worst-case text budget.
    # This counts code units conservatively, not total Python heap bytes.
    MAX_ROWS = 6144
    MAX_CHARACTERS = 3 * 1024 * 1024
    MAX_TEXT_UNITS = 4 * 1024 * 1024

    def __init__(self):
        self.rows = []
        self.remaining = self.MAX_CHARACTERS
        self.text_units = self.MAX_TEXT_UNITS

    def add(self, row):
        if self.rows is None:
            return
        if (len(self.rows) >= self.MAX_ROWS or type(row) is not tuple
                or not all(type(value) is str for value in row)):
            self.rows = None
            return
        self.remaining -= sum(map(len, row))
        # One non-ASCII character can widen an entire string, but it
        # cannot widen the separately allocated fields in this row.
        self.text_units -= sum(len(value) * (1 if value.isascii() else 4) for value in row)
        if self.remaining < 0 or self.text_units < 0:
            self.rows = None
            return
        self.rows.append(row)


class SQLiteStore:
    """One handle owns one thread-bound, explicitly controlled connection."""

    def __init__(self, connection, *, binding=None):
        self._binding = binding
        self.connection = connection
        self.connection.text_factory = _sql_text
        self.closed = False

    @classmethod
    def connect(cls, path, *, create=False, selection=None):
        requested = _path(path)
        if create:
            return cls._initialize(requested)
        if selection is None:
            try:
                # SQLite looks up recovery files beside the resolved main file.
                target = requested.resolve(strict=True)
                selection = DatabaseSelection.capture(requested, target)
            except FileNotFoundError as error:
                raise LedgerError("NOT_FOUND", "Database path does not exist.") from error
        else:
            # Initialization and CLI output checks already selected a file.
            # Do not adopt a different hot database before the first PRAGMA.
            if requested != selection.requested:
                raise OSError("The selected database request changed.")
            selection.check()
        target = selection.target
        _preflight(target, selection.identity)
        selection.check_binding()
        connection = None
        try:
            # URI mode=rw avoids implicitly creating a database after a race.
            connection = sqlite3.connect(target.as_uri() + "?mode=rw", uri=True,
                                         timeout=5.0, isolation_level=None)
            # A first read can roll back a hot journal. Check the published
            # identity again after opening, before SQLite reads any pages.
            selection.check_binding()
            store = cls(connection, binding=selection)
            store.execute("PRAGMA foreign_keys=ON")
            store.execute("PRAGMA busy_timeout=5000")
            store.validate_live_format()
            store.execute("PRAGMA synchronous=FULL")
            selection.check_binding()
            return store
        except BaseException as error:
            if connection is not None:
                _close_after_failure(connection, error)
            raise

    @classmethod
    def _initialize(cls, target):
        # Build in an owned directory on the same filesystem. No SQLite
        # initialization statement ever runs against the public target path.
        _require_new_target(target)
        parent = target.parent.resolve(strict=True)
        directory = parent.stat()
        with _staged_database(parent) as (staged, published_stat, pin):
            connection = sqlite3.connect(staged.as_uri() + "?mode=rw", uri=True,
                                         timeout=5.0, isolation_level=None)
            try:
                _same_file(staged, published_stat)
                store = cls(connection)
                store.execute("PRAGMA foreign_keys=ON")
                store.execute("PRAGMA journal_mode=DELETE")
                store.execute("PRAGMA synchronous=FULL")
                store.begin(write=True)
                for statement in _SCHEMA:
                    store.execute(statement)
                store.execute("INSERT INTO ledger_format VALUES (?, ?)", (SCHEMA_VERSION, PROFILE))
                store.execute(f"PRAGMA application_id={APPLICATION_ID}")
                store.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                store.commit()
            except BaseException as error:
                _close_after_failure(connection, error)
                raise
            else:
                connection.close()
            _same_file(staged, published_stat)
            fd = os.open(staged, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            try:
                if not os.path.samestat(os.fstat(fd), published_stat):
                    raise LedgerError("IO_ERROR", "Staged database was replaced before sync.")
                os.fsync(fd)
            finally:
                os.close(fd)
            _require_new_target(target)
            _same_file(staged, published_stat)
            try:
                with link_file(pin, target, directory) as fd:
                    # Publication has happened. Never delete a public target as
                    # cleanup, even if directory sync or reopening now fails.
                    _fsync_directory(fd)
            except FileExistsError as error:
                raise LedgerError("IDENTITY_CONFLICT", "Database target already exists; it will not be overwritten.") from error
        _same_file(target, published_stat)
        selection = DatabaseSelection(target, parent / target.name, published_stat, directory)
        result = cls.connect(target, selection=selection)
        try:
            result.check_database()
        except BaseException as error:
            _close_after_failure(result, error)
            raise
        return result

    def validate_live_format(self):
        self._validate_format()
        if self.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise LedgerError("UNSUPPORTED_PROFILE", "Database journal mode is not the supported DELETE profile.")

    def _validate_format(self):
        try:
            version = self.execute("PRAGMA user_version").fetchone()[0]
            application = self.execute("PRAGMA application_id").fetchone()[0]
            tables = {row[0] for row in self.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if version != SCHEMA_VERSION or application != APPLICATION_ID or tables != {
                "ledger_format", "records", "payloads", "operations", "refs"
            }:
                raise LedgerError("UNSUPPORTED_VERSION", "Unknown or incompatible local Ledger format.")
            if self.execute("SELECT version, profile FROM ledger_format").fetchall() != [(SCHEMA_VERSION, PROFILE)]:
                raise LedgerError("UNSUPPORTED_VERSION", "Unknown or incompatible local Ledger format header.")
            required = {"records": {"id", "kind", "data"}, "payloads": {"blob_ref", "data"},
                        "operations": {"scope", "kind", "key", "data", "result_ref"},
                        "refs": {"source_id", "field", "target_id"}}
            for table, columns in required.items():
                if {row[1] for row in self.execute(f"PRAGMA table_info({table})")} != columns:
                    raise LedgerError("UNSUPPORTED_VERSION", "Unknown local Ledger table layout.")
            if _layout(self.connection) != _expected_layout():
                raise LedgerError("UNSUPPORTED_VERSION", "Unknown local Ledger schema, indexes or triggers.")
        except sqlite3.DatabaseError as error:
            code = getattr(error, "sqlite_errorcode", 0) & 255
            if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                raise LedgerError("INTEGRITY_FAILURE", "Cannot read the existing Ledger format.") from error
            # Lock contention and I/O failure do not establish corruption.
            # Preserve their SQLite codes for the public service error mapper.
            raise

    def execute(self, sql, parameters=()):
        return self.connection.execute(sql, parameters)

    def begin(self, write=False):
        # A live handle may outlast a file replacement or a schema change.
        # Private builds and already isolated snapshot copies have no binding.
        if self._binding is not None:
            self._binding.check_binding()
        self.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if self._binding is not None:
            self.validate_live_format()

    def check_database(self):
        if self._binding is not None:
            self._binding.check()

    def commit(self):
        self.execute("COMMIT")

    def rollback(self):
        self.execute("ROLLBACK")

    def close(self):
        if not self.closed:
            self.connection.close()
            self.closed = True

    @staticmethod
    def _decode(text):
        try:
            if type(text) is not str:
                raise ValueError("record is not text")
            value = parse_json(text.encode("utf-8"), limit=MAX_JSON, label="stored record")
            if not isinstance(value, dict):
                raise ValueError("record is not an object")
            return value
        except (ValueError, TypeError, UnicodeError, LedgerError) as error:
            raise LedgerError("INTEGRITY_FAILURE", "Stored metadata is not a valid record.") from error

    def record(self, identity):
        row = self.execute("SELECT kind, data FROM records WHERE id=?", (identity,)).fetchone()
        return None if row is None else (row[0], self._decode(row[1]))

    def operation(self, scope, kind, key):
        row = self.execute("SELECT data FROM operations WHERE scope=? AND kind=? AND key=?",
                           (scope, kind, key)).fetchone()
        return None if row is None else self._decode(row[0])

    def payload(self, blob_ref, limit):
        info = self.execute("SELECT typeof(data),length(data) FROM payloads WHERE blob_ref=?", (blob_ref,)).fetchone()
        if info is None:
            raise LedgerError("INTEGRITY_FAILURE", "Persisted Blob bytes are missing.", details={"blob_ref": blob_ref})
        # length(TEXT) counts characters only up to its first NUL. Reject its
        # storage class before fetching any bytes or trusting that size bound.
        if info[0] != "blob":
            raise LedgerError("INTEGRITY_FAILURE", "Persisted Blob is not binary data.", details={"blob_ref": blob_ref})
        if info[1] > limit:
            raise LedgerError("INTEGRITY_FAILURE", "Persisted Blob bytes exceed the supported length.", details={"blob_ref": blob_ref})
        data = self.execute("SELECT data FROM payloads WHERE blob_ref=?", (blob_ref,)).fetchone()[0]
        if type(data) is not bytes:
            raise LedgerError("INTEGRITY_FAILURE", "Persisted Blob is not binary data.", details={"blob_ref": blob_ref})
        return data

    def verification_blob_keys(self):
        # One malformed TEXT value must not abort the iterator. Stable IDs
        # are ASCII and at most 256 bytes. Do not return an unbounded bad key.
        for (key,) in self.execute(
            "SELECT CASE WHEN typeof(id)='text' AND length(CAST(id AS BLOB))<=256 "
            "THEN CAST(id AS BLOB) END FROM records WHERE kind='blob' ORDER BY id"
        ):
            checkpoint()
            yield key.decode("ascii") if key is not None and key.isascii() else None

    def matches_metadata(self, sample):
        # A previous transaction conveys no authority over this one. Reread
        # both projections in full. Their row arities (3 and 5) are distinct.
        # This handle is thread-bound. Only the comparison may use the
        # native decoder. BLOBs still arrive as bytes and cannot match TEXT.
        factory = self.connection.text_factory
        decoder = _comparison_decoder(self.connection) if factory is _sql_text else factory
        try:
            self.connection.text_factory = decoder
            expected = iter(sample)
            end = object()
            for query in (_RECORD_ROWS, _OPERATION_ROWS):
                # Tracebacks may retain the iterator after rollback. Finish
                # this statement before any error reaches the caller.
                with owned(self.execute(query), sqlite3.Cursor.close) as rows:
                    while True:
                        try:
                            row = next(rows, end)
                        except sqlite3.OperationalError as error:
                            # Execute and checkpoint faults stay outside this handler.
                            if factory is not _sql_text or decoder is not str or not _native_text_failure(error, rows):
                                raise
                            raise LedgerError("INTEGRITY_FAILURE", "Stored SQL text is not valid UTF-8.") from None
                        if row is end:
                            break
                        checkpoint()
                        if row != next(expected, end):
                            return False
            return next(expected, end) is end
        except UnicodeDecodeError as error:
            raise LedgerError("INTEGRITY_FAILURE", "Stored SQL text is not valid UTF-8.") from error
        finally:
            self.connection.text_factory = factory

    def operation_records(self, sample=None):
        for row in self.execute(_OPERATION_ROWS):
            checkpoint()
            if sample is not None:
                sample.add(row)
            scope, kind, key, result_ref, raw = row
            record = self._decode(raw)
            if (scope, kind, key, result_ref) != (
                record.get("idempotency_scope_ref"), record.get("operation_kind"),
                record.get("idempotency_key"), record.get("result_ref")
            ):
                raise LedgerError("INTEGRITY_FAILURE", "Stored operation index differs from its immutable record.")
            yield record

    def metadata(self, sample=None):
        metadata = empty_metadata()
        for row in self.execute(_RECORD_ROWS):
            checkpoint()
            if sample is not None:
                sample.add(row)
            identity, kind, raw = row
            if kind not in KINDS:
                raise LedgerError("INTEGRITY_FAILURE", "Stored record has an unknown kind.")
            record = self._decode(raw)
            if record.get(KINDS[kind][1]) != identity:
                raise LedgerError("INTEGRITY_FAILURE", "Stored owned identity index differs from its immutable record.")
            metadata[KINDS[kind][0]].append(record)
        try:
            metadata["idempotency_records"] = sorted(self.operation_records(sample), key=lambda item: (
                item["idempotency_scope_ref"], item["operation_kind"], item["idempotency_key"]))
        except (KeyError, TypeError) as error:
            raise LedgerError("INTEGRITY_FAILURE", "Stored operation metadata is invalid.") from error
        return metadata

    def insert_record(self, kind, record):
        self.execute("INSERT INTO records(id,kind,data) VALUES (?,?,?)", (
            record[KINDS[kind][1]], kind, canonical_bytes(record).decode("utf-8")))

    def insert_references(self, kind, record):
        for row in reference_rows(kind, record):
            self.execute("INSERT INTO refs(source_id,field,target_id) VALUES (?,?,?)", row)

    def insert_payload(self, blob_ref, data):
        self.execute("INSERT INTO payloads(blob_ref,data) VALUES (?,?)", (blob_ref, data))

    def insert_operation(self, record):
        self.execute("INSERT INTO operations(scope,kind,key,data,result_ref) VALUES (?,?,?,?,?)", (
            record["idempotency_scope_ref"], record["operation_kind"], record["idempotency_key"],
            canonical_bytes(record).decode("utf-8"), record["result_ref"]))
