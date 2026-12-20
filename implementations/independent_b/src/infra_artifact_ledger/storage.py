"""Independent B's physical format. This is deliberately not A's SQLite schema."""
from contextlib import ExitStack, contextmanager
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


def require_same_file(path, expected):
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
    if not os.path.samestat(info, expected):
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
    require_same_file(path, info)
    if len(header) != 100:
        raise OSError('incomplete database header inspection')
    c.require(header[:16] == b'SQLite format 3\x00'
              and int.from_bytes(header[68:72], 'big') == APPLICATION_ID
              and int.from_bytes(header[60:64], 'big') == 1,
              'not an independent B database; use portable import', 'UNSUPPORTED_VERSION')
    c.require(header[18:20] == b'\x01\x01', 'unsupported journal mode', 'UNSUPPORTED_PROFILE')
    _check_sidecars(path)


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


class DatabaseBinding:
    """Retain both the caller's name and SQLite's journal location."""

    def __init__(self, requested, target, identity, directory):
        self.requested = requested
        self.target = target
        self.identity = identity
        self.directory = directory

    @classmethod
    def capture(cls, requested, target):
        directory = target.parent.stat()
        return cls(requested, target, target.lstat(), directory)

    def check(self, *, sidecars=False):
        # A redirected directory can contain a hard link to the same inode
        # but name entirely different rollback files.
        try:
            parent = self.requested.parent.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise OSError('database directory unavailable') from exc
        if parent != self.target.parent or not os.path.samestat(self.directory, parent.stat()):
            raise OSError('database directory changed')
        require_same_file(self.target, self.identity)
        if sidecars:
            _check_sidecars(self.target)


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


def connect(binding):
    path = binding.target
    binding.check()
    _check_header(path, binding.identity)
    binding.check()
    # A competing writer briefly takes a shared lock before it can reserve
    # the database. Give COMMIT time to outlast that lock without replaying.
    db = sqlite3.connect(path.as_uri() + '?mode=rw',
                         uri=True, isolation_level=None, timeout=5.0)
    try:
        db.text_factory = decode_text
        binding.check(sidecars=True)
        db.execute('PRAGMA synchronous=FULL')
        db.execute('PRAGMA trusted_schema=OFF')
        validate_format(db)
        binding.check(sidecars=True)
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


@contextmanager
def _descriptor(fd):
    try:
        yield fd
    except BaseException as primary:
        try:
            os.close(fd)
        except BaseException as cleanup:
            primary.add_note('Descriptor close also failed: ' + type(cleanup).__name__)
        raise
    else:
        os.close(fd)


def sync_directory(fd):
    os.fsync(fd)


@contextmanager
def _link_from_fd(source_fd, target, expected_parent):
    # linkat follows only our held procfs descriptor. The destination is
    # one new name relative to the directory whose identity was checked.
    with _descriptor(os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)) as directory:
        if not os.path.samestat(expected_parent, os.fstat(directory)):
            raise OSError('publication directory changed')
        os.link(f'/proc/self/fd/{source_fd}', target.name, dst_dir_fd=directory, follow_symlinks=True)
        yield directory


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
        parent = path.parent.resolve(strict=True)
        identity = parent.stat()
        with ExitStack() as pins:
            # Keep the original descriptor through the build. Reopening the
            # staging name for fsync could silently adopt another database.
            with _closing(tempfile.NamedTemporaryFile(
                    prefix='.ledger-b-', dir=parent, delete=False)) as source:
                built = os.fstat(source.fileno())
                stage = Path(source.name)
                require_same_file(stage, built)
                db = sqlite3.connect(stage.as_uri() + '?mode=rw', uri=True, isolation_level=None)
                try:
                    require_same_file(stage, built)
                    db.execute('PRAGMA synchronous=FULL')
                    db.executescript('BEGIN IMMEDIATE;' + SCHEMA
                        + f'PRAGMA application_id={APPLICATION_ID}; PRAGMA user_version=1; COMMIT;')
                except BaseException as exc:
                    _close_after_failure(db, exc)
                    raise
                else:
                    db.close()
                fd = source.fileno()
                os.fsync(fd)
                # Pin the built file even after closing the writable stream.
                # O_PATH avoids closing a normal SQLite file after publication.
                pin = pins.enter_context(_descriptor(os.open(f'/proc/self/fd/{fd}', os.O_PATH)))
            # Recheck after the build. A journal created *after* publication
            # may belong to a legitimate writer on the new database.
            _require_unused(path)
            require_same_file(stage, built)
            with _link_from_fd(pin, path, identity) as directory:
                published = True
                sync_directory(directory)
        binding = DatabaseBinding(path, parent / path.name, built, identity)
        opened = connect(binding)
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
        binding.check()
    except BaseException as exc:
        _close_after_failure(opened, exc)
        if isinstance(exc, OSError):
            raise c.LedgerError('IO_ERROR', 'published database changed',
                                details={'target_published': True}) from exc
        raise
    return opened, binding


def open_connection(path, selection=None):
    path = path_value(path)
    try:
        if selection is None:
            target = path.parent.resolve(strict=True) / path.name
            selection = DatabaseBinding.capture(path, target)
        elif selection.requested != path:
            raise OSError('database request changed')
        return connect(selection), selection
    except FileNotFoundError as exc:
        raise c.LedgerError('NOT_FOUND', 'database does not exist') from exc
    except sqlite3.DatabaseError as exc:
        raise c.LedgerError(read_error_code(exc), 'database open failed') from exc
    except (OSError, RuntimeError) as exc:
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


class Output:
    """Retain the checked destination across bundle generation and publication."""

    def __init__(self, path):
        requested = path_value(path)
        self.parent = requested.parent
        try:
            directory = self.parent.resolve(strict=True)
            self.identity = directory.stat()
        except RuntimeError as exc:
            raise c.LedgerError('INVALID_INPUT', 'output path contains a loop') from exc
        except OSError as exc:
            raise c.LedgerError('IO_ERROR', 'output directory unavailable') from exc
        self.target = directory / requested.name
        self.source = None
        self.published = None

    def check(self):
        try:
            if self.source is not None:
                self.source.check()
            if not (os.path.samestat(self.identity, self.parent.stat())
                    and os.path.samestat(self.identity, self.target.parent.stat())):
                raise OSError('output directory changed')
            if self.published is not None:
                verified, changed_ns = self.published
                if _check_output(self.target, verified).st_ctime_ns != changed_ns:
                    raise OSError('published output changed')
        except (OSError, RuntimeError) as exc:
            raise c.LedgerError('IO_ERROR', 'output path changed') from exc


def _check_output(path, verified):
    current = path.lstat()
    if (not os.path.samestat(verified, current) or verified.st_size != current.st_size
            or verified.st_mtime_ns != current.st_mtime_ns):
        raise OSError('output changed after verification')
    return current


@contextmanager
def _output_stage(fd, name):
    stage = Path(name)
    created = os.fstat(fd)
    try:
        yield stage
    except BaseException as primary:
        _remove_stage(stage, primary, created)
        raise
    else:
        _remove_stage(stage, expected=created)


def _write_output(fd, raw):
    with _closing(os.fdopen(fd, 'w+b', closefd=False)) as stream:
        stream.write(raw)
        stream.flush()
        os.fsync(fd)
        verified = os.fstat(fd)
        stream.seek(0)
        for offset in range(0, len(raw), 1048576):
            expected = raw[offset:offset + 1048576]
            c.require(stream.read(len(expected)) == expected,
                      'output content verification failed', 'INTEGRITY_FAILURE')
        c.require(stream.read(1) == b'',
                  'output length verification failed', 'INTEGRITY_FAILURE')
        return verified


@contextmanager
def _publication(destination, raw):
    target = destination.target
    destination.check()
    try:
        fd, name = tempfile.mkstemp(prefix='.ledger-b-output-', dir=target.parent)
        with _descriptor(fd):
            with _output_stage(fd, name) as stage:
                verified = _write_output(fd, raw)
                destination.check()
                _check_output(stage, verified)
                with _link_from_fd(fd, target, destination.identity) as directory:
                    sync_directory(directory)
            # Creating and removing hard links legitimately changes ctime.
            destination.published = verified, os.fstat(fd).st_ctime_ns
            destination.check()
            yield
            # Recheck actual bytes after the other file and ledger close.
            # The descriptor is still pinned to the file that we verified.
            destination.check()
            for offset in range(0, len(raw), 1048576):
                part = raw[offset:offset + 1048576]
                if os.pread(fd, len(part), offset) != part:
                    raise OSError('published output changed')
        destination.check()
    except FileExistsError as exc:
        raise c.LedgerError('IDENTITY_CONFLICT', 'output target exists') from exc
    except OSError as exc:
        raise c.LedgerError('IO_ERROR', 'output publication failed') from exc


def publish(path, raw, pending=None):
    """Publish one file, optionally deferring final verification through a CLI call."""
    destination = path if isinstance(path, Output) else Output(path)
    publication = _publication(destination, raw)
    if pending is None:
        with publication:
            pass
    else:
        pending.enter_context(publication)


def _remove_stage(path, primary=None, expected=None):
    try:
        if expected is not None:
            require_same_file(path, expected)
        os.unlink(path)
    except BaseException as exc:
        if primary is not None:
            primary.add_note('Temporary file cleanup also failed: ' + type(exc).__name__)
        elif isinstance(exc, OSError):
            raise c.LedgerError('IO_ERROR', 'temporary file cleanup failed') from exc
        else:
            raise
