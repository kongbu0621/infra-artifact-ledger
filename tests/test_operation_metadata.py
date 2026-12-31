"""A new SQL snapshot is mandatory even after a successful operation lookup."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger
from infra_artifact_ledger import service, sqlite_store
if __package__:
    from .acceptance_helpers import ARTIFACT, SCOPE, append, create, encode
else:
    from acceptance_helpers import ARTIFACT, SCOPE, append, create, encode

CREATE = (SCOPE, 'create_artifact', 'create-quarterly')
APPEND = (SCOPE, 'append_version', 'append-v1')


class OperationMetadataTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)/'ledger.sqlite'
        self.ledger = initialize(self.path)
        self.addCleanup(self.ledger.close)
        self.ledger.execute(encode(create()))
        request, payloads = append()
        self.ledger.execute(encode(request), payloads=payloads)
        self.store = self.ledger._store

    def unlocked(self):
        self.assertFalse(self.store.connection.in_transaction)
        with closing(sqlite3.connect(self.path, timeout=0)) as peer:
            peer.execute('BEGIN EXCLUSIVE')
            peer.rollback()

    def error(self, code, lookup=CREATE):
        with self.assertRaises(LedgerError) as caught:
            self.ledger.get_operation(*lookup)
        self.assertEqual((caught.exception.code, caught.exception.commit_state), (code, 'not_applicable'))
        self.unlocked()

    def test_every_hit_rereads_both_tables_and_returns_fresh_objects(self):
        calls = []
        before = self.path.read_bytes()
        self.store.connection.set_trace_callback(calls.append)
        with patch.object(service, 'validate_metadata', wraps=service.validate_metadata) as validate:
            first = self.ledger.get_operation(*CREATE)
            first['result']['artifact_id'] = 'artifact:changed'
            first['idempotency_record'].clear()
            self.unlocked()
            self.assertEqual(self.ledger.get_record('artifact', ARTIFACT)['artifact_id'], ARTIFACT)
            second = self.ledger.get_operation(*APPEND)
            self.assertEqual(second['result']['version_id'], 'version:quarterly-v1')
            third = self.ledger.get_operation(*CREATE)
            self.assertEqual(third['result']['artifact_id'], ARTIFACT)
            self.assertEqual(third['idempotency_record']['result_ref'], ARTIFACT)
            self.assertEqual(validate.call_count, 1)
            with open_ledger(self.path) as other:
                self.assertEqual(other.get_operation(*CREATE), third)
            self.assertEqual(validate.call_count, 2)
        for sql in (sqlite_store._RECORD_ROWS, sqlite_store._OPERATION_ROWS):
            self.assertEqual(calls.count(sql), 3)
        self.assertFalse(any(' FROM payloads' in sql for sql in calls))
        self.assertEqual(self.path.read_bytes(), before)
        self.unlocked()

    def test_change_to_unrelated_record_or_operation_never_passes(self):
        # Same connection, external connection, equal row counts, and changes
        # to lookup columns alone must all invalidate the old validation.
        statements = [
            "UPDATE records SET data=replace(data,'available','unavailab') WHERE kind='blob'",
            "UPDATE records SET data=CAST(data AS BLOB) WHERE kind='blob'",
            "UPDATE records SET kind='manifest' WHERE kind='content_root'",
            "UPDATE operations SET result_ref='version:other' WHERE kind='append_version'",
            "UPDATE operations SET data='{}' WHERE kind='append_version'",
            "UPDATE operations SET key='append-v2' WHERE kind='append_version'",
            "DELETE FROM records WHERE kind='version'",
        ]
        for external in (False, True):
            for sql in statements:
                with self.subTest(external=external, sql=sql):
                    # Fresh separate files keep committed damage out of the next case.
                    path = self.path.with_name('copy.sqlite')
                    path.write_bytes(self.path.read_bytes())
                    with open_ledger(path) as ledger, closing(sqlite3.connect(path, isolation_level=None)) as peer:
                        ledger.get_operation(*CREATE)
                        db = peer if external else ledger._store.connection
                        db.execute('PRAGMA foreign_keys=OFF')
                        self.assertEqual(db.execute(sql).rowcount, 1)
                        for _ in range(2):
                            with self.assertRaises(LedgerError) as caught:
                                ledger.get_operation(*CREATE)
                            self.assertEqual(caught.exception.code, 'INTEGRITY_FAILURE')
                            self.assertEqual(caught.exception.commit_state, 'not_applicable')
                            self.assertFalse(ledger._store.connection.in_transaction)
                    path.unlink()

    def test_external_append_and_removal_of_last_receipt_revalidate(self):
        # Count validations on this reader only. The writer validates its own commit.
        with patch.object(self.ledger, '_metadata', wraps=self.ledger._metadata) as validate:
            expected = self.ledger.get_operation(*CREATE)
            with open_ledger(self.path) as peer:
                peer.execute(encode(create('artifact:other', key='other-key')))
            self.assertEqual(self.ledger.get_operation(*CREATE), expected)
            self.assertEqual(validate.call_count, 2)
            self.assertEqual(self.ledger.get_operation(SCOPE,'create_artifact','other-key')['result']['artifact_id'],
                             'artifact:other')
            self.assertEqual(validate.call_count, 2)
            self.store.execute("DELETE FROM operations WHERE key='other-key'")
            self.assertEqual(self.ledger.get_operation(*CREATE), expected)
            self.assertEqual(validate.call_count, 3)
            self.error('NOT_FOUND',(SCOPE,'create_artifact','other-key'))
            self.assertIsNone(self.ledger._operation_rows)

    def test_typed_rows_unicode_and_both_limits(self):
        sample = sqlite_store.MetadataSample()
        sample.add(('a',) * 3)
        sample.add(('b', b'c', 'd'))
        self.assertIsNone(sample.rows)
        self.ledger.execute(encode(create('artifact:other', key='追加\x00key')))
        expected = self.ledger.get_operation(*CREATE)
        rows = self.ledger._operation_rows
        self.assertTrue(any('追加\x00key' in row for row in rows))
        count = len(rows)
        size = sum(len(value) for row in rows for value in row)
        for n, chars, passes in ((count, size, 1), (count-1, size, 2), (count, size-1, 2)):
            with self.subTest(n=n,chars=chars), open_ledger(self.path) as ledger, \
                    patch.multiple(sqlite_store.MetadataSample, MAX_CHARACTERS=chars, MAX_ROWS=n), \
                    patch.object(service,'validate_metadata',wraps=service.validate_metadata) as validate:
                for _ in range(2):
                    self.assertEqual(ledger.get_operation(*CREATE), expected)
                self.assertEqual(validate.call_count, passes)
                self.assertEqual(ledger._operation_rows is None, passes==2)

    def test_payload_damage_is_not_a_metadata_failure(self):
        expected = self.ledger.get_operation(*APPEND)
        self.store.execute("UPDATE payloads SET data=x'78'")
        self.assertEqual(self.ledger.get_operation(*APPEND), expected)
        with self.assertRaises(LedgerError) as error:
            self.ledger.read_blob('blob:quarterly-v1')
        self.assertEqual(error.exception.code, 'INTEGRITY_FAILURE')
        self.unlocked()

    def test_comparison_interruption_and_sqlite_failure(self):
        expected = self.ledger.get_operation(*CREATE)
        with patch.object(sqlite_store, 'checkpoint', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.ledger.get_operation(*APPEND)
        self.assertIsNone(self.ledger._operation_rows)
        self.unlocked()
        original = self.store.execute
        for code, label in ((sqlite3.SQLITE_BUSY,'BUSY'),(sqlite3.SQLITE_IOERR_READ,'IO_ERROR'),
                            (sqlite3.SQLITE_CORRUPT,'INTEGRITY_FAILURE')):
            for query in (sqlite_store._RECORD_ROWS, sqlite_store._OPERATION_ROWS):
                def broken(sql, *args):
                    if sql == query:
                        error = sqlite3.DatabaseError('read failed')
                        error.sqlite_errorcode = code
                        raise error
                    return original(sql, *args)
                self.assertEqual(self.ledger.get_operation(*CREATE),expected)
                with self.subTest(query=query,code=code),patch.object(self.store,'execute',broken):
                    self.error(label)
                    self.assertIsNone(self.ledger._operation_rows)
        self.assertEqual(self.ledger.get_operation(*CREATE),expected)

    def test_late_failure_and_close_do_not_publish_a_sample(self):
        real = self.store.rollback
        def interrupted():
            real()
            raise OSError('late failure')
        with patch.object(self.store,'rollback',interrupted):
            self.error('IO_ERROR')
        self.assertIsNone(self.ledger._operation_rows)
        self.ledger.get_operation(*CREATE)
        self.assertIsNotNone(self.ledger._operation_rows)
        self.ledger.execute(encode(create()))
        self.assertIsNone(self.ledger._operation_rows)
        self.ledger.get_operation(*CREATE)
        self.ledger.close()
        self.assertIsNone(self.ledger._operation_rows)

    def test_unrelated_format_change_and_moved_path(self):
        self.ledger.get_operation(*CREATE)
        self.store.execute("PRAGMA user_version=9999")
        self.error('UNSUPPORTED_VERSION')
        self.store.execute('PRAGMA user_version='+str(sqlite_store.SCHEMA_VERSION))
        self.ledger.get_operation(*CREATE)
        moved = self.path.with_suffix('.previous')
        self.path.rename(moved)
        self.path.write_bytes(moved.read_bytes())
        self.error('IO_ERROR')

    def test_other_process_can_publish_between_queries(self):
        expected = self.ledger.get_operation(*APPEND)
        request = self.path.with_suffix('.json')
        request.write_bytes(encode(create('artifact:child', key='child')))
        env = dict(os.environ, PYTHONPATH=str(Path(service.__file__).resolve().parents[1]))
        child = subprocess.run([sys.executable, '-PB', Path(__file__).with_name('acceptance_helpers.py'),
                                'write', self.path, request, '-', '-', '-'],
                               capture_output=True, timeout=20, check=True, env=env)
        self.assertEqual(child.stderr, b'')
        self.assertEqual(json.loads(child.stdout)['result_ref'], 'artifact:child')
        receipt = self.ledger.get_operation(SCOPE, 'create_artifact', 'child')
        self.assertEqual(receipt['result']['artifact_id'], 'artifact:child')
        self.assertEqual(self.ledger.get_operation(*APPEND), expected)
        self.unlocked()

    def test_successive_hits_still_check_response_and_current_location(self):
        expected = self.ledger.get_operation(*CREATE)
        with patch.object(service, 'MAX_JSON', 10):
            self.error('RESOURCE_LIMIT')
        self.assertIsNone(self.ledger._operation_rows)
        self.assertEqual(self.ledger.get_operation(*CREATE), expected)
        with patch.object(self.ledger, '_check_location',
                          side_effect=[None, LedgerError('IO_ERROR', 'changed')]) as check:
            self.error('IO_ERROR')
            self.assertEqual(check.call_count, 2)
        self.assertIsNone(self.ledger._operation_rows)
        self.assertEqual(self.ledger.get_operation(*CREATE), expected)
