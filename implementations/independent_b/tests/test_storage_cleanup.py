"""B opens/initializes/publishes without losing primary failures or handles."""
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger, storage
from test_public_contract import create, wire


class BuildFault:
    def __init__(self, real, primary, cleanup):
        self.real, self.primary, self.cleanup = real, primary, cleanup
        self.closes = 0

    def __getattr__(self, name):
        return getattr(self.real, name)

    def execute(self, *args):
        cursor = self.real.execute(*args)
        cursor.close()
        raise self.primary

    def close(self):
        self.closes += 1
        self.real.close()
        raise self.cleanup


class StorageCleanupTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def original_cause(self, error, original):
        seen = set()
        while error is not original and error is not None and id(error) not in seen:
            seen.add(id(error))
            error = error.__cause__
        self.assertIs(error, original)

    def test_database_paths_preserve_host_bytes_and_reject_invalid_names(self):
        for invalid in ('', str(self.root / 'bad\x00name'), str(self.root / 'bad\ud800')):
            for action in (initialize, open_ledger):
                with self.subTest(action=action.__name__, path=invalid):
                    with self.assertRaises(LedgerError) as caught:
                        action(invalid).close()
                    self.assertEqual(caught.exception.code, 'INVALID_INPUT')
        self.assertEqual(list(self.root.iterdir()), [])
        name = os.fsdecode(b'report-\xff?#%20.sqlite')
        path = self.root / name
        with initialize(path) as ledger:
            result = ledger.execute(wire(create()))
        with open_ledger(path) as ledger:
            self.assertEqual(ledger.execute(wire(create())), dict(result, replayed=True))
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_sidecar_arriving_during_build_is_preserved(self):
        # A real hot journal can be replayed (and removed) on the first
        # SQLite read, even when it belongs to an unrelated database.
        donor = self.root / 'donor'
        with initialize(donor) as ledger:
            ledger.execute(wire(create()))
        db = sqlite3.connect(donor, isolation_level=None)
        try:
            db.execute('PRAGMA cache_size=1')
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE b_objects SET document=zeroblob(100000)')
            journal = (self.root / 'donor-journal').read_bytes()
            self.assertEqual(journal[:8], bytes.fromhex('d9d505f920a163d7'))
        finally:
            db.close()

        sync = os.fsync
        for suffix in ('-journal', '-wal', '-shm'):
            with self.subTest(suffix=suffix):
                path = self.root / ('new' + suffix)
                sidecar = Path(str(path) + suffix)
                def arrive(fd):
                    sync(fd)
                    if not sidecar.exists():
                        sidecar.write_bytes(journal)
                with patch.object(os, 'fsync', side_effect=arrive):
                    with self.assertRaises(LedgerError) as caught:
                        initialize(path).close()
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IDENTITY_CONFLICT', 'not_applicable'))
                self.assertEqual(sidecar.read_bytes(), journal)
                self.assertFalse(path.exists())
                self.assertFalse(list(self.root.glob('.ledger-b-*')))

    def test_writer_after_publication_keeps_its_active_journal(self):
        path = self.root / 'shared'
        journal = self.root / 'shared-journal'
        sync = storage.sync_directory
        writers = []
        def start_writer(directory):
            sync(directory)
            writer = sqlite3.connect(path, isolation_level=None)
            writers.append(writer)
            writer.execute('BEGIN IMMEDIATE')
            writer.execute('UPDATE b_format SET name=name || "-pending"')
            self.assertTrue(journal.is_file())
        try:
            with patch.object(storage, 'sync_directory', side_effect=start_writer):
                with initialize(path) as reader:
                    self.assertEqual(reader.verify()['counts']['artifacts'], 0)
                    self.assertTrue(writers[0].in_transaction)
                    self.assertTrue(journal.is_file())
                    writers[0].execute('ROLLBACK')
        finally:
            for writer in writers:
                writer.close()
        self.assertFalse(journal.exists())
        with open_ledger(path) as ledger:
            self.assertFalse(ledger.execute(wire(create()))['replayed'])

    def test_init_does_not_return_a_replacement_database(self):
        for stage in ('sync_directory', 'connect', '_remove_stage'):
            with self.subTest(stage=stage):
                path = self.root / stage
                other = self.root / 'existing'
                with initialize(other) as ledger:
                    ledger.execute(wire(create()))
                expected = other.read_bytes()
                original = getattr(storage, stage)
                connections = []
                def replace(*args):
                    result = original(*args)
                    if stage == 'connect':
                        connections.append(result)
                    other.replace(path)
                    return result
                with patch.object(storage, stage, side_effect=replace):
                    with self.assertRaises(LedgerError) as caught:
                        initialize(path).close()
                self.assertEqual((caught.exception.code, caught.exception.details),
                                 ('IO_ERROR', {'target_published': True}))
                for db in connections:
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute('SELECT 1')
                self.assertEqual(path.read_bytes(), expected)
                self.assertFalse(list(self.root.glob('.ledger-b-*')))

    def test_replacement_at_reopen_cannot_supply_a_new_header_baseline(self):
        path = self.root / 'published'
        other = self.root / 'other'
        sidecar = self.root / 'published-journal'
        donor = self.root / 'donor'
        initialize(donor).close()
        db = sqlite3.connect(donor, isolation_level=None)
        try:
            db.execute('PRAGMA cache_size=1')
            db.execute('BEGIN IMMEDIATE')
            db.execute('UPDATE b_format SET name=zeroblob(100000)')
            hot = (self.root / 'donor-journal').read_bytes()
            self.assertEqual(hot[:8], bytes.fromhex('d9d505f920a163d7'))
            image = donor.read_bytes()
        finally:
            db.close()
        other.write_bytes(image)
        connect = storage.connect

        def replace(*args, **kwargs):
            other.replace(path)
            sidecar.write_bytes(hot)
            return connect(*args, **kwargs)

        with patch.object(storage, 'connect', side_effect=replace):
            with self.assertRaises(LedgerError) as caught:
                initialize(path).close()
        self.assertEqual((caught.exception.code, caught.exception.commit_state, caught.exception.details),
                         ('IO_ERROR', 'not_applicable', {'target_published': True}))
        self.assertTrue(sidecar.exists(), 'reopened a different database and consumed its journal')
        self.assertEqual(sidecar.read_bytes(), hot)
        self.assertEqual(path.read_bytes(), image)
        self.assertFalse(list(self.root.glob('.ledger-b-*')))

    def test_replaced_stage_is_neither_published_nor_unlinked(self):
        for phase in ('built', 'cleanup'):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory(dir=self.root) as folder:
                root = Path(folder)
                path = root / 'new'
                other = root / 'existing'
                with initialize(other) as ledger:
                    ledger.execute(wire(create()))
                saved = other.read_bytes()
                replaced = []

                def swap():
                    stage, = root.glob('.ledger-b-*')
                    other.replace(stage)
                    replaced.append(stage)

                class SwapOnClose(sqlite3.Connection):
                    def close(self):
                        super().close()
                        swap()

                connect = sqlite3.connect
                remove = storage._remove_stage

                def build(*args, **kwargs):
                    if not replaced:
                        kwargs['factory'] = SwapOnClose
                    return connect(*args, **kwargs)

                def cleanup(*args, **kwargs):
                    swap()
                    return remove(*args, **kwargs)

                hook = (patch.object(sqlite3, 'connect', side_effect=build) if phase == 'built'
                        else patch.object(storage, '_remove_stage', side_effect=cleanup))
                with hook, self.assertRaises(LedgerError) as caught:
                    initialize(path).close()
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertEqual(caught.exception.details, {'target_published': phase == 'cleanup'})
                self.assertEqual(len(replaced), 1)
                self.assertEqual(replaced[0].read_bytes(), saved)
                self.assertEqual(path.exists(), phase == 'cleanup')
                if path.exists():
                    with open_ledger(path) as ledger:
                        self.assertEqual(ledger.verify()['counts']['artifacts'], 0)

    def test_header_inspection_failure_never_falls_back_to_sqlite(self):
        path = self.root / 'original'
        initialize(path).close()
        expected = path.read_bytes()
        for failure in (OSError('spawn'), subprocess.TimeoutExpired('header', 5),
                        subprocess.CalledProcessError(1, 'header'), None):
            with self.subTest(failure=failure):
                with patch.object(subprocess, 'run', side_effect=failure,
                                  return_value=subprocess.CompletedProcess([], 0, b'short')), \
                     patch.object(storage.sqlite3, 'connect') as connect:
                    with self.assertRaises(LedgerError) as caught:
                        open_ledger(path).close()
                self.assertEqual(caught.exception.code, 'IO_ERROR')
                connect.assert_not_called()
                self.assertEqual(path.read_bytes(), expected)
        with open_ledger(path) as db:
            self.assertEqual(db.verify()['counts']['artifacts'], 0)

    def test_header_is_bound_to_the_original_file_before_and_after_read(self):
        real_run = subprocess.run
        for phase in ('before', 'after'):
            with self.subTest(phase=phase):
                path = self.root / phase
                other = self.root / 'replacement'
                initialize(path).close()
                initialize(other).close()
                expected = other.read_bytes()
                def swap(*args, **kwargs):
                    if phase == 'before':
                        other.replace(path)
                    result = real_run(*args, **kwargs)
                    if phase == 'after':
                        other.replace(path)
                    return result
                with patch.object(subprocess, 'run', side_effect=swap) as helper, \
                     patch.object(storage.sqlite3, 'connect') as connect:
                    with self.assertRaises(LedgerError) as caught:
                        open_ledger(path).close()
                helper.assert_called_once()
                connect.assert_not_called()
                self.assertEqual(caught.exception.code, 'IO_ERROR')
                self.assertEqual(path.read_bytes(), expected)
                if phase == 'before':
                    self.assertIsInstance(caught.exception.__cause__.__cause__, subprocess.CalledProcessError)

    def test_open_primary_survives_close_interruption(self):
        path = self.root / 'existing.sqlite'
        initialize(path).close()
        before = path.read_bytes()
        for cleanup_type in (KeyboardInterrupt, SystemExit):
            with self.subTest(cleanup=cleanup_type.__name__):
                db = sqlite3.connect(path, isolation_level=None)
                primary = sqlite3.OperationalError('original open read failure')
                primary.sqlite_errorcode = sqlite3.SQLITE_BUSY
                fault = BuildFault(db, primary, cleanup_type('close'))
                try:
                    with patch.object(storage.sqlite3, 'connect', return_value=fault):
                        with self.assertRaises(BaseException) as caught:
                            open_ledger(path)
                    self.assertIsInstance(caught.exception, LedgerError)
                    self.assertEqual(caught.exception.code, 'BUSY')
                    self.original_cause(caught.exception, primary)
                    self.assertEqual(fault.closes, 1)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        db.execute('SELECT 1')
                finally:
                    db.close()
                self.assertEqual(path.read_bytes(), before)
                with open_ledger(path) as ledger:
                    self.assertEqual(ledger.verify()['counts']['idempotency_records'], 0)

    def test_initialization_build_error_survives_secondary_close_failure(self):
        real_connect = sqlite3.connect
        for primary_type in (sqlite3.OperationalError, KeyboardInterrupt, SystemExit):
            for cleanup_type in (OSError, KeyboardInterrupt, SystemExit):
                with self.subTest(primary=primary_type.__name__, cleanup=cleanup_type.__name__):
                    path = self.root / (primary_type.__name__ + cleanup_type.__name__ + '.sqlite')
                    primary = primary_type('original build failure')
                    captured = []
                    def connect(*args, **kwargs):
                        fault = BuildFault(real_connect(*args, **kwargs), primary, cleanup_type('close'))
                        captured.append(fault)
                        return fault
                    try:
                        with patch.object(storage.sqlite3, 'connect', side_effect=connect):
                            with self.assertRaises(BaseException) as caught:
                                initialize(path)
                        if isinstance(primary, Exception):
                            self.assertIsInstance(caught.exception, LedgerError)
                            self.assertEqual((caught.exception.code, caught.exception.details),
                                             ('IO_ERROR', {'target_published': False}))
                            self.original_cause(caught.exception, primary)
                        else:
                            self.assertIs(caught.exception, primary)
                        self.assertEqual(len(captured), 1)
                        self.assertEqual(captured[0].closes, 1)
                        self.assertFalse(path.exists())
                        self.assertFalse(list(self.root.glob('.ledger-b-*')))
                    finally:
                        for fault in captured:
                            fault.real.close()
                    initialize(path).close()

    def test_stage_cleanup_preserves_initialization_failure_before_and_after_publication(self):
        for published in (False, True):
            for primary_type in (OSError, KeyboardInterrupt, SystemExit):
                for cleanup_type in (KeyboardInterrupt, SystemExit):
                    with self.subTest(published=published, primary=primary_type.__name__, cleanup=cleanup_type.__name__):
                        path = self.root / f'{published}-{primary_type.__name__}-{cleanup_type.__name__}.sqlite'
                        primary = primary_type('original publication failure')
                        target = patch.object(storage, 'sync_directory', side_effect=primary) if published else \
                                 patch.object(storage.os, 'link', side_effect=primary)
                        with target, patch.object(storage.os, 'unlink', side_effect=cleanup_type('stage cleanup')):
                            with self.assertRaises(BaseException) as caught:
                                initialize(path)
                        if isinstance(primary, Exception):
                            self.assertIsInstance(caught.exception, LedgerError)
                            self.assertEqual((caught.exception.code, caught.exception.details),
                                             ('IO_ERROR', {'target_published': published}))
                            self.original_cause(caught.exception, primary)
                        else:
                            self.assertIs(caught.exception, primary)
                        self.assertEqual(path.exists(), published)
                        if published:
                            with open_ledger(path) as ledger:
                                self.assertEqual(ledger.verify()['counts']['idempotency_records'], 0)

    def test_initialized_handle_is_closed_if_stage_cleanup_prevents_return(self):
        real_connect = storage.connect
        for cleanup_type in (OSError, KeyboardInterrupt, SystemExit):
            with self.subTest(cleanup=cleanup_type.__name__):
                path = self.root / (cleanup_type.__name__ + '.sqlite')
                opened = []
                def capture(*args):
                    db = real_connect(*args)
                    opened.append(db)
                    return db
                error = cleanup_type('stage cleanup')
                try:
                    with patch.object(storage, 'connect', side_effect=capture), \
                         patch.object(storage.os, 'unlink', side_effect=error):
                        with self.assertRaises(BaseException) as caught:
                            initialize(path)
                    if isinstance(error, OSError):
                        self.assertIsInstance(caught.exception, LedgerError)
                        self.assertEqual(caught.exception.code, 'IO_ERROR')
                        self.original_cause(caught.exception, error)
                    else:
                        self.assertIs(caught.exception, error)
                    self.assertEqual(len(opened), 1)
                    with self.assertRaises(sqlite3.ProgrammingError):
                        opened[0].execute('SELECT 1')
                finally:
                    for db in opened:
                        db.close()
                before = path.read_bytes()
                with open_ledger(path) as ledger:
                    self.assertEqual(ledger.verify()['counts']['idempotency_records'], 0)
                with self.assertRaises(LedgerError) as conflict:
                    initialize(path)
                self.assertEqual(conflict.exception.code, 'IDENTITY_CONFLICT')
                self.assertEqual(path.read_bytes(), before)

    def test_output_publication_error_survives_stage_cleanup_interruption(self):
        for published in (False, True):
            for cleanup_type in (KeyboardInterrupt, SystemExit):
                with self.subTest(published=published, cleanup=cleanup_type.__name__):
                    target = self.root / f'{published}-{cleanup_type.__name__}.bin'
                    primary = OSError('output publication failed')
                    failure = patch.object(storage, 'sync_directory', side_effect=primary) if published else \
                              patch.object(storage.os, 'link', side_effect=primary)
                    with failure, patch.object(storage.os, 'unlink', side_effect=cleanup_type('stage cleanup')):
                        with self.assertRaises(BaseException) as caught:
                            storage.publish(target, b'complete output')
                    self.assertIsInstance(caught.exception, LedgerError)
                    self.assertEqual(caught.exception.code, 'IO_ERROR')
                    self.original_cause(caught.exception, primary)
                    self.assertEqual(target.exists(), published)
                    if published:
                        self.assertEqual(target.read_bytes(), b'complete output')

    def test_output_cleanup_interruption_alone_is_reported(self):
        for cleanup_type in (KeyboardInterrupt, SystemExit):
            with self.subTest(cleanup=cleanup_type.__name__):
                target = self.root / (cleanup_type.__name__ + '.bin')
                error = cleanup_type('stage cleanup only')
                with patch.object(storage.os, 'unlink', side_effect=error):
                    with self.assertRaises(BaseException) as caught:
                        storage.publish(target, b'complete output')
                self.assertIs(caught.exception, error)
                self.assertEqual(target.read_bytes(), b'complete output')

    def test_callers_handled_exception_does_not_hide_new_stage_failure(self):
        real_connect = storage.connect
        for operation in ('init', 'publish'):
            for cleanup_type in (OSError, KeyboardInterrupt, SystemExit):
                with self.subTest(operation=operation, cleanup=cleanup_type.__name__):
                    path = self.root / (operation + cleanup_type.__name__)
                    opened = []
                    def capture(*args):
                        db = real_connect(*args)
                        opened.append(db)
                        return db
                    error = cleanup_type('new stage cleanup failure')
                    try:
                        try:
                            raise ValueError('already handled by caller')
                        except ValueError:
                            with patch.object(storage, 'connect', side_effect=capture), \
                                 patch.object(storage.os, 'unlink', side_effect=error):
                                with self.assertRaises(BaseException) as caught:
                                    if operation == 'init':
                                        initialize(path)
                                    else:
                                        storage.publish(path, b'complete output')
                            if isinstance(error, OSError):
                                self.assertIsInstance(caught.exception, LedgerError)
                                self.original_cause(caught.exception, error)
                            else:
                                self.assertIs(caught.exception, error)
                        if operation == 'init':
                            self.assertEqual(len(opened), 1)
                            with self.assertRaises(sqlite3.ProgrammingError):
                                opened[0].execute('SELECT 1')
                        else:
                            self.assertEqual(path.read_bytes(), b'complete output')
                    finally:
                        for db in opened:
                            db.close()
