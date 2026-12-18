"""Independent B's physical format. This is deliberately not A's SQLite schema."""
from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from urllib.parse import quote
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
        result = Path(path).absolute()
        c.require('\x00' not in str(result), 'NUL in path')
        return result
    except (TypeError, ValueError) as exc:
        raise c.LedgerError('INVALID_INPUT', 'invalid database path') from exc


def decode_text(raw):
    # The default adapter reports malformed SQLite TEXT as an uncoded
    # OperationalError, which is indistinguishable from a failed connection.
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError as exc:
        raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored UTF-8 text') from exc


def connect(path):
    # Inspect the fixed header before SQLite can recover a foreign hot journal.
    # A clean-file application_id check after connecting would be too late.
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with _closing(os.fdopen(fd, 'rb')) as source:
        header = source.read(100)
    c.require(len(header) == 100 and header[:16] == b'SQLite format 3\x00'
              and int.from_bytes(header[68:72], 'big') == APPLICATION_ID
              and int.from_bytes(header[60:64], 'big') == 1,
              'not an independent B database; use portable import', 'UNSUPPORTED_VERSION')
    # A competing writer briefly takes a shared lock before it can reserve
    # the database. Give COMMIT time to outlast that lock without replaying.
    db = sqlite3.connect('file:' + quote(str(path), safe='/') + '?mode=rw',
                         uri=True, isolation_level=None, timeout=5.0)
    try:
        db.text_factory = decode_text
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA trusted_schema=OFF')
        c.require(db.execute('PRAGMA application_id').fetchone()[0] == APPLICATION_ID
                  and db.execute('PRAGMA user_version').fetchone()[0] == 1,
                  'not an independent B database; use portable import', 'UNSUPPORTED_VERSION')
        c.require(db.execute('SELECT name FROM b_format').fetchall() == [('independent-b-v1',)],
                  'B format marker', 'UNSUPPORTED_VERSION')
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


def initialize_connection(path):
    path = path_value(path)
    for candidate in (path, *(Path(str(path) + tail) for tail in ('-journal', '-wal', '-shm'))):
        c.require(not os.path.lexists(candidate), 'database target exists', 'IDENTITY_CONFLICT')
    stage = None
    published = False
    opened = None
    primary = None
    try:
        fd, stage = tempfile.mkstemp(prefix='.ledger-b-', dir=path.parent)
        os.close(fd)
        db = sqlite3.connect(stage, isolation_level=None)
        try:
            db.execute('PRAGMA synchronous=FULL')
            db.executescript('BEGIN IMMEDIATE;' + SCHEMA
                + f'PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version=1; COMMIT;')
        except BaseException as exc:
            _close_after_failure(db, exc)
            raise
        else:
            db.close()
        with _closing(open(stage, 'rb')) as source:
            os.fsync(source.fileno())
        # Hard-link publication is exclusive, including dangling symlinks.
        os.link(stage, path)
        published = True
        sync_directory(path.parent)
        opened = connect(path)
        return opened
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
                _remove_stage(stage, primary)
            except BaseException as exc:
                # A failed finally prevents the caller receiving this handle.
                if opened is not None:
                    _close_after_failure(opened, exc)
                raise


def open_connection(path):
    path = path_value(path)
    try:
        info = path.lstat()
        c.require(stat.S_ISREG(info.st_mode), 'database must be a regular file')
        return connect(path)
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


def _remove_stage(path, primary=None):
    try:
        os.unlink(path)
    except BaseException as exc:
        if primary is not None:
            primary.add_note('Temporary file cleanup also failed: ' + type(exc).__name__)
        elif isinstance(exc, OSError):
            raise c.LedgerError('IO_ERROR', 'temporary file cleanup failed') from exc
        else:
            raise
