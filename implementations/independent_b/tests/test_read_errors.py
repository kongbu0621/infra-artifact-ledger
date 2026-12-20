"""SQLite fault categories must survive public read and CLI boundaries."""
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger
from infra_artifact_ledger import storage
from test_public_contract import append, create, wire


def database_error(code):
    error = sqlite3.OperationalError('injected SQLite failure')
    error.sqlite_errorcode = code
    return error


CASES = (
    (sqlite3.SQLITE_IOERR_READ, 'IO_ERROR'),
    (sqlite3.SQLITE_IOERR_FSYNC, 'IO_ERROR'),
    (sqlite3.SQLITE_FULL, 'IO_ERROR'),
    (sqlite3.SQLITE_CANTOPEN, 'IO_ERROR'),
    (sqlite3.SQLITE_READONLY, 'IO_ERROR'),
    (sqlite3.SQLITE_PERM, 'IO_ERROR'),
    (sqlite3.SQLITE_INTERRUPT, 'IO_ERROR'),
    (sqlite3.SQLITE_ABORT_ROLLBACK, 'IO_ERROR'),
    (sqlite3.SQLITE_AUTH, 'IO_ERROR'),
    (sqlite3.SQLITE_BUSY, 'BUSY'),
    (sqlite3.SQLITE_LOCKED_SHAREDCACHE, 'BUSY'),
    (sqlite3.SQLITE_CORRUPT, 'INTEGRITY_FAILURE'),
    (sqlite3.SQLITE_NOTADB, 'INTEGRITY_FAILURE'),
    (sqlite3.SQLITE_ERROR, 'INTEGRITY_FAILURE'),
)


class ReadErrorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.path = self.root/'ledger.sqlite'
        self.ledger = initialize(self.path)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.ledger.close)
        self.ledger.execute(wire(create()))
        self.ledger.execute(wire(append()), payloads={'blob:one': b'original\x00\xff'})

    def test_read_failures_preserve_category_and_handle_can_continue(self):
        real = self.ledger._db
        before = self.path.read_bytes()
        reads = (
            lambda: self.ledger.get_record('artifact', 'artifact:report'),
            lambda: self.ledger.get_history('artifact:report'),
            lambda: self.ledger.get_operation('demo:scope', 'append_version', 'append'),
            lambda: self.ledger.read_blob('blob:one'),
            self.ledger.verify,
            self.ledger.export_bundle,
        )
        for code, expected in CASES:
            for statement in ('BEGIN', 'SELECT'):
                for index, read in enumerate(reads):
                    with self.subTest(code=code, statement=statement, read=index):
                        class Fault:
                            def __getattr__(self, name):
                                return getattr(real, name)

                            def execute(self, sql, *args):
                                if sql.startswith(statement):
                                    raise database_error(code)
                                return real.execute(sql, *args)
                        with patch.object(self.ledger, '_db', Fault()):
                            with self.assertRaises(LedgerError) as caught:
                                read()
                        self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                         (expected, 'not_applicable'))
                        self.assertFalse(real.in_transaction)
                        self.assertEqual(self.path.read_bytes(), before)
                        self.assertEqual(self.ledger.read_blob('blob:one'), b'original\x00\xff')
        self.assertEqual(self.ledger.verify()['counts']['idempotency_records'], 2)

    def test_unowned_payload_and_missing_content_block_export_and_writes(self):
        history = self.ledger.get_history('artifact:report')
        receipt = self.ledger.get_operation('demo:scope', 'create_artifact', 'create')
        db = self.ledger._db
        for kind, expression in (('artifact', "x''"), ('version', "CAST(x'ff' AS TEXT)"),
                                 ('content_root', 'zeroblob(5)'), ('blob', 'NULL')):
            with self.subTest(kind=kind):
                db.execute('UPDATE b_objects SET content=' + expression + ' WHERE kind=?', (kind,))
                before = self.path.read_bytes()
                try:
                    self.assertEqual(self.ledger.get_history('artifact:report'), history)
                    self.assertEqual(self.ledger.get_operation('demo:scope', 'create_artifact', 'create'), receipt)
                    for operation, state in (
                        (self.ledger.verify, 'not_applicable'),
                        (self.ledger.export_bundle, 'not_applicable'),
                        (lambda: self.ledger.execute(wire(create())), 'committed'),
                        (lambda: self.ledger.execute(wire(create('artifact:new', 'new'))), 'not_committed'),
                    ):
                        with self.assertRaises(LedgerError) as caught:
                            operation()
                        error = caught.exception
                        self.assertEqual((error.code, error.commit_state), ('INTEGRITY_FAILURE', state))
                        if state == 'committed':
                            self.assertEqual(error.details['result_ref'], 'artifact:report')
                            self.assertEqual(error.details['recorded_at'], receipt['idempotency_record']['recorded_at'])
                        self.assertFalse(db.in_transaction)
                        self.assertEqual(self.path.read_bytes(), before)
                finally:
                    db.execute('UPDATE b_objects SET content=? WHERE kind=?',
                               (b'original\x00\xff' if kind == 'blob' else None, kind))
        self.assertEqual(self.ledger.verify()['verified_blob_count'], 1)

    def test_empty_blob_is_present_but_empty_content_on_other_objects_is_damage(self):
        request = append(version='version:empty', blob='blob:empty', root='root:empty', key='empty', raw=b'')
        self.ledger.execute(wire(request), payloads={'blob:empty': b''})
        self.assertEqual(self.ledger.read_blob('blob:empty'), b'')
        self.assertEqual(self.ledger.verify()['verified_blob_count'], 2)
        self.ledger._db.execute("UPDATE b_objects SET content=x'' WHERE owned_id='artifact:report'")
        with self.assertRaises(LedgerError) as caught:
            self.ledger.verify()
        self.assertEqual(caught.exception.code, 'INTEGRITY_FAILURE')
        self.assertEqual(set(caught.exception.details), {'failures', 'truncated'})
        self.assertEqual(self.ledger.read_blob('blob:empty'), b'')

    def test_damaged_blob_id_cannot_overflow_the_verification_report(self):
        # Duplicating this key in the metadata reason and Blob location exceeds 8 MiB.
        self.ledger._db.execute("UPDATE b_objects SET owned_id=? WHERE kind='blob'", ('x' * 4200000,))
        before = self.path.read_bytes()
        with self.assertRaises(LedgerError) as caught:
            self.ledger.verify()
        error = caught.exception
        self.assertEqual((error.code, error.commit_state), ('INTEGRITY_FAILURE', 'not_applicable'))
        self.assertLessEqual(len(wire(error.envelope())) + 1, 8 * 1024 * 1024)
        self.assertIn('blob', {f['location'] for f in error.details['failures']})
        self.assertNotIn('x' * 257, str(error.details))
        self.assertFalse(self.ledger._db.in_transaction)
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_blob_index_text_keeps_verify_report_and_checks_other_blobs(self):
        request = append(version='version:two', blob='blob:two', root='root:two', key='second', raw=b'ok')
        self.ledger.execute(wire(request), payloads={'blob:two': b'ok'})
        db = self.ledger._db
        db.execute("UPDATE b_objects SET owned_id=CAST(x'ff' AS TEXT) WHERE owned_id='blob:one'")
        db.execute("UPDATE b_objects SET content=? WHERE owned_id='blob:two'", (b'xx',))
        before = self.path.read_bytes()
        with self.assertRaises(LedgerError) as caught:
            self.ledger.verify()
        error = caught.exception
        self.assertEqual((error.code, error.commit_state), ('INTEGRITY_FAILURE', 'not_applicable'))
        self.assertIsInstance(error.details, dict)
        self.assertEqual(set(error.details), {'failures', 'truncated'})
        self.assertFalse(error.details['truncated'])
        self.assertIn('blob:two', {item['location'] for item in error.details['failures']})
        self.assertFalse(db.in_transaction)
        self.assertEqual(self.path.read_bytes(), before)

    def test_interrupted_operation_scan_is_not_corruption(self):
        db = self.ledger._db
        before = self.path.read_bytes()
        for key in ('append', 'absent'):
            with self.subTest(key=key):
                scanning = False

                def trace(statement):
                    nonlocal scanning
                    scanning = ' FROM b_operations' in statement and ' WHERE ' not in statement

                db.set_trace_callback(trace)
                db.set_progress_handler(lambda: int(scanning), 1)
                try:
                    with self.assertRaises(LedgerError) as caught:
                        self.ledger.get_operation('demo:scope', 'append_version', key)
                finally:
                    db.set_progress_handler(None, 0)
                    db.set_trace_callback(None)
                error = caught.exception
                self.assertEqual(error.__cause__.sqlite_errorcode, sqlite3.SQLITE_INTERRUPT)
                self.assertEqual((error.code, error.commit_state), ('IO_ERROR', 'not_applicable'))
                self.assertFalse(db.in_transaction)
                recorded = self.ledger.get_operation('demo:scope', 'append_version', 'append')
                self.assertEqual(recorded['result']['version_id'], 'version:one')
                self.assertEqual(self.path.read_bytes(), before)

    def test_open_failures_preserve_category_and_existing_database(self):
        before = self.path.read_bytes()
        for code, expected in CASES:
            with self.subTest(code=code):
                with patch.object(storage.sqlite3, 'connect', side_effect=database_error(code)):
                    with self.assertRaises(LedgerError) as caught:
                        open_ledger(self.path)
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 (expected, 'not_applicable'))
                self.assertEqual(self.path.read_bytes(), before)
                with open_ledger(self.path) as reopened:
                    self.assertEqual(reopened.verify()['counts']['idempotency_records'], 2)

    def test_cli_read_error_envelope_and_exit_codes(self):
        before = self.path.read_bytes()
        program = '''import sqlite3, sys
from unittest.mock import patch
from infra_artifact_ledger import cli, storage
error = sqlite3.OperationalError('injected SQLite failure')
error.sqlite_errorcode = int(sys.argv[2])
with patch.object(storage.sqlite3, 'connect', side_effect=error):
    code = cli.main(['verify', '--db', sys.argv[1]])
sys.exit(code)
'''
        for code, expected, exit_code in ((sqlite3.SQLITE_IOERR_READ, 'IO_ERROR', 1),
                                          (sqlite3.SQLITE_INTERRUPT, 'IO_ERROR', 1),
                                          (sqlite3.SQLITE_BUSY, 'BUSY', 6),
                                          (sqlite3.SQLITE_CORRUPT, 'INTEGRITY_FAILURE', 5)):
            with self.subTest(code=code):
                argv = [sys.executable, *(['-I'] if sys.flags.isolated else []),
                        '-c', program, str(self.path), str(code)]
                result = subprocess.run(argv, capture_output=True, timeout=10)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                self.assertEqual(result.stderr, b'')
                self.assertEqual(result.stdout.count(b'\n'), 1)
                response = json.loads(result.stdout)
                self.assertEqual((response['status'], response['code'], response['commit_state']),
                                 ('ERROR', expected, 'not_applicable'))
                self.assertEqual(self.path.read_bytes(), before)


if __name__ == '__main__':
    unittest.main()
