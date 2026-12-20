"""Independent B's physical format. This is deliberately not A's SQLite schema."""
from contextlib import contextmanager
from functools import lru_cache
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
import sys
import tempfile
from . import contract as c

APPLICATION_ID = 0x414C4231  # ALB1; private storage identity, never portable.
SCHEMA = '''
CREATE TABLE b_objects (
    owned_id TEXT PRIMARY KEY NOT NULL,
    kind TEXT NOT NULL,
    document BLOB NOT NULL,
    content BLOB
);
CREATE TABLE b_operations (
    scope TEXT NOT NULL,
    kind TEXT NOT NULL,
    request_key TEXT NOT NULL,
    document BLOB NOT NULL,
    PRIMARY KEY (scope, kind, request_key)
);
CREATE TABLE b_format (name TEXT PRIMARY KEY NOT NULL);
INSERT INTO b_format VALUES ('independent-b-v1');
'''


def path_value(path):
    try:
        value = os.fspath(path)
        c.require(isinstance(value, str) and value and '\x00' not in value, 'invalid path')
        os.fsencode(value)
        return Path(value).absolute()
    except (TypeError, ValueError) as exc:
        raise c.LedgerError('INVALID_INPUT', 'invalid database path') from exc


def decode_text(raw):
    # The default adapter reports malformed SQLite TEXT as an uncoded
    # OperationalError, which is indistinguishable from a failed connection.
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored UTF-8 text') from exc


def _require_same_file(path, expected):
    try:
        current = path.lstat()
    except OSError as exc:
        raise OSError('database binding unavailable') from exc
    if not os.path.samestat(expected, current):
        raise OSError('database path was replaced')


def _check_header(path, expected):
    # SQLite could recover a foreign hot journal even on the first PRAGMA.
    # Closing a raw descriptor here would drop this process's POSIX locks
    # on the file, including locks held by another live SQLite connection.
    info = path.lstat()
    # On initial publication the file identity is already known. Never
    # adopt a replacement as the baseline for header inspection or recovery.
    if expected is not None and not os.path.samestat(info, expected):
        raise OSError('published database was replaced')
    c.require(stat.S_ISREG(info.st_mode), 'database must be a regular file')
    c.require(info.st_size >= 100, 'short database header', 'UNSUPPORTED_VERSION')
    if not sys.executable:
        raise OSError('no interpreter for database header inspection')
    try:
        result = subprocess.run(
            [sys.executable, '-ISB', Path(__file__).with_name('_header.py'),
             path, str(info.st_dev), str(info.st_ino)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            check=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as exc:
        raise OSError('database header inspection failed') from exc
    header = result.stdout
    _require_same_file(path, info)
    if len(header) != 100:
        raise OSError('incomplete database header inspection')
    c.require(header[:16] == b'SQLite format 3\x00'
              and int.from_bytes(header[68:72], 'big') == APPLICATION_ID
              and int.from_bytes(header[60:64], 'big') == 1,
              'not an independent B database; use portable import', 'UNSUPPORTED_VERSION')
    c.require(header[18:20] == b'\x01\x01', 'unsupported journal mode', 'UNSUPPORTED_PROFILE')
    _check_sidecars(path)
    return info


def _check_sidecars(path):
    # A DELETE database can have a live rollback journal. Check only the
    # directory entry, leaving recovery and concurrent writers to SQLite.
    for suffix in ('-wal', '-shm', '-journal'):
        try:
            info = os.lstat(str(path) + suffix)
        except FileNotFoundError:
            continue
        c.require(suffix == '-journal', 'unexpected WAL sidecar', 'UNSUPPORTED_PROFILE')
        c.require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1,
                  'invalid rollback journal', 'INTEGRITY_FAILURE')


def check_binding(path, expected):
    _require_same_file(path, expected)
    _check_sidecars(path)


def _layout(db):
    return tuple(db.execute('SELECT type,name,tbl_name,sql FROM main.sqlite_master ORDER BY type,name'))


@lru_cache(maxsize=1)
def _expected_schema():
    # Include SQLite's automatic indexes and the exact B table constraints.
    with _closing(sqlite3.connect(':memory:')) as reference:
        reference.executescript(SCHEMA)
        return _layout(reference)


def validate_format(db):
    c.require(db.execute('PRAGMA application_id').fetchone()[0] == APPLICATION_ID
              and db.execute('PRAGMA user_version').fetchone()[0] == 1,
              'not an independent B database; use portable import', 'UNSUPPORTED_VERSION')
    c.require(db.execute('PRAGMA journal_mode').fetchone() == ('delete',),
              'unsupported journal mode', 'UNSUPPORTED_PROFILE')
    c.require(_layout(db) == _expected_schema(), 'unknown B schema', 'UNSUPPORTED_VERSION')
    c.require(db.execute('SELECT name FROM b_format').fetchall() == [('independent-b-v1',)],
              'B format marker', 'UNSUPPORTED_VERSION')


def connect(path, expected=None):
    info = _check_header(path, expected)
    # A competing writer briefly takes a shared lock before it can reserve
    # the database. Give COMMIT time to outlast that lock without replaying.
    db = sqlite3.connect(path.as_uri() + '?mode=rw',
                         uri=True, isolation_level=None, timeout=5.0)
    try:
        db.text_factory = decode_text
        check_binding(path, info)
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA trusted_schema=OFF')
        validate_format(db)
        _require_same_file(path, info)
        return db
    except BaseException as exc:
        _close_after_failure(db, exc)
        raise


def _close_after_failure(resource, primary):
    try:
        resource.close()
    except BaseException as cleanup:
        primary.add_note('Resource close also failed: ' + type(cleanup).__name__)


@contextmanager
def _closing(resource):
    # A file's normal __exit__ may replace a read/write/verification failure
    # with a second error from flushing or closing the same handle.
    try:
        yield resource
    except BaseException as primary:
        _close_after_failure(resource, primary)
        raise
    else:
        resource.close()


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    except BaseException as primary:
        try:
            os.close(fd)
        except BaseException as cleanup:
            primary.add_note('Directory close also failed: ' + type(cleanup).__name__)
        raise
    else:
        os.close(fd)


def _require_unused(path):
    # Dangling symlinks reserve a name too. Inspection failures other than a
    # missing entry must not be mistaken for permission to publish there.
    for suffix in ('', '-journal', '-wal', '-shm'):
        try:
            os.lstat(str(path) + suffix)
        except FileNotFoundError:
            continue
        raise c.LedgerError('IDENTITY_CONFLICT', 'database or recovery file exists')


def initialize_connection(path):
    path = path_value(path)
    stage = None
    published = False
    opened = None
    primary = None
    try:
        _require_unused(path)
        # Keep the original descriptor through the build. Reopening the
        # staging name for fsync could silently adopt another database.
        with _closing(tempfile.NamedTemporaryFile(
                prefix='.ledger-b-', dir=path.parent, delete=False)) as source:
            built = os.fstat(source.fileno())
            stage = Path(source.name)
            _require_same_file(stage, built)
            db = sqlite3.connect(stage.as_uri() + '?mode=rw', uri=True, isolation_level=None)
            try:
                _require_same_file(stage, built)
                db.execute('PRAGMA synchronous=FULL')
                db.executescript('BEGIN IMMEDIATE;' + SCHEMA
                    + f'PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version=1; COMMIT;')
            except BaseException as exc:
                _close_after_failure(db, exc)
                raise
            else:
                db.close()
            os.fsync(source.fileno())
        # Recheck after the build. A journal created *after* publication
        # may belong to a legitimate writer on the new database.
        _require_unused(path)
        _require_same_file(stage, built)
        os.link(stage, path)
        published = True
        sync_directory(path.parent)
        _require_same_file(path, built)
        opened = connect(path, built)
    except FileExistsError as exc:
        primary = c.LedgerError('IDENTITY_CONFLICT', 'database target exists')
        raise primary from exc
    except (OSError, sqlite3.Error) as exc:
        primary = c.LedgerError('IO_ERROR', 'database initialization failed',
                                details={'target_published': published})
        raise primary from exc
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if stage is not None:
            try:
                _remove_stage(stage, primary, built)
            except BaseException as exc:
                # A failed finally prevents the caller receiving this handle.
                if opened is not None:
                    _close_after_failure(opened, exc)
                    if isinstance(exc, c.LedgerError):
                        exc.details = {'target_published': True}
                raise
    # The published name must still designate the file we built, including
    # after a concurrent rename during reopen or staging-link removal.
    try:
        _require_same_file(path, built)
    except BaseException as exc:
        _close_after_failure(opened, exc)
        if isinstance(exc, OSError):
            raise c.LedgerError('IO_ERROR', 'published database changed',
                                details={'target_published': True}) from exc
        raise
    return opened, path, built


def open_connection(path):
    path = path_value(path)
    try:
        info = path.lstat()
        return connect(path, info), path, info
    except FileNotFoundError as exc:
        raise c.LedgerError('NOT_FOUND', 'database does not exist') from exc
    except sqlite3.DatabaseError as exc:
        raise c.LedgerError(read_error_code(exc), 'database open failed') from exc
    except OSError as exc:
        raise c.LedgerError('IO_ERROR', 'database open failed') from exc


def read_error_code(exc):
    # Extended SQLite codes retain their primary category in the low byte.
    # An unavailable disk or denied access is not evidence of corrupt data.
    code = getattr(exc, 'sqlite_errorcode', 0) & 255
    if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
        return 'BUSY'
    # Python rejects closed or foreign-thread handles without a SQLite code.
    # A cancelled read or denied connection also says nothing about integrity.
    if code in (0, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN,
                sqlite3.SQLITE_READONLY, sqlite3.SQLITE_PERM, sqlite3.SQLITE_AUTH,
                sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_ABORT):
        return 'IO_ERROR'
    return 'INTEGRITY_FAILURE'


def publish(path, raw):
    """Publish one complete new file. A two-file export is not an atomic pair."""
    target = path_value(path)
    stage = None
    primary = None
    try:
        fd, stage = tempfile.mkstemp(prefix='.ledger-b-output-', dir=target.parent)
        with _closing(os.fdopen(fd, 'w+b')) as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            for offset in range(0, len(raw), 1048576):
                expected = raw[offset:offset + 1048576]
                c.require(stream.read(len(expected)) == expected,
                          'output content verification failed', 'INTEGRITY_FAILURE')
            c.require(stream.read(1) == b'',
                      'output length verification failed', 'INTEGRITY_FAILURE')
        os.link(stage, target)
        sync_directory(target.parent)
    except FileExistsError as exc:
        primary = c.LedgerError('IDENTITY_CONFLICT', 'output target exists')
        raise primary from exc
    except OSError as exc:
        primary = c.LedgerError('IO_ERROR', 'output publication failed')
        raise primary from exc
    except BaseException as exc:
        primary = exc
        raise
    finally:
        if stage is not None:
            _remove_stage(stage, primary)


def _remove_stage(path, primary=None, expected=None):
    try:
        if expected is not None:
            _require_same_file(path, expected)
        os.unlink(path)
    except BaseException as exc:
        if primary is not None:
            primary.add_note('Temporary file cleanup also failed: ' + type(exc).__name__)
        elif isinstance(exc, OSError):
            raise c.LedgerError('IO_ERROR', 'temporary file cleanup failed') from exc
        else:
            raise
