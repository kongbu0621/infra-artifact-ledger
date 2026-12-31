"""Preserve SQL value, failure and reader lifetime semantics across both scans."""
from contextlib import closing
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize
from infra_artifact_ledger import sqlite_store as store
from infra_artifact_ledger._checkpoints import checkpoint_scope
if __package__:
    from .acceptance_helpers import SCOPE, append, create, encode
else:
    from acceptance_helpers import SCOPE, append, create, encode


class ReceiptDecodingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'reports.sqlite'
        self.ledger = initialize(self.path)
        self.addCleanup(self.ledger.close)
        self.key = (SCOPE, 'create_artifact', 'create-quarterly')
        self.ledger.execute(encode(create()))
        request, payloads = append()
        self.ledger.execute(encode(request), payloads=payloads)
        self.ledger.execute(encode(create('artifact:other', key='工程😀\x00e\u0301')))
        self.sql = self.ledger._store
        self.db = self.sql.connection
        self.expected = self.read()

    def read(self):
        return self.ledger.get_operation(*self.key)

    def released(self):
        self.assertIs(self.db.text_factory, store._sql_text)
        self.assertFalse(self.db.in_transaction)
        with closing(sqlite3.connect(self.path, timeout=0)) as peer:
            peer.execute('BEGIN EXCLUSIVE')
            peer.rollback()

    def test_decoder_scope_and_unmodified_iteration(self):
        expected = str if sys.implementation.name == "cpython" and sys.version_info[:2] == (3, 12) else bytes.decode
        self.check_decoder(expected)

    def test_explicit_codec_keeps_original_scan(self):
        with patch.object(store, '_comparison_decoder', return_value=bytes.decode):
            self.check_decoder(bytes.decode)

    def check_decoder(self, expected):
        saved = self.path.read_bytes()
        count = len(self.ledger._operation_rows)
        calls = []
        real = self.sql.execute
        def trace(sql, *args):
            calls.append((sql, self.db.text_factory))
            return real(sql, *args)
        ticks = []
        with patch.object(self.sql, 'execute', trace), checkpoint_scope(lambda: ticks.append(1)):
            self.assertEqual(self.read(), self.expected)
        self.assertEqual([q for q, fn in calls if fn is expected],
                         [store._RECORD_ROWS, store._OPERATION_ROWS])
        self.assertTrue(all(fn is store._sql_text for q, fn in calls
                            if q not in (store._RECORD_ROWS, store._OPERATION_ROWS)))
        self.assertGreaterEqual(len(ticks), count)
        self.released()
        self.assertEqual(self.path.read_bytes(), saved)
        self.assertTrue(any('工程😀\x00e\u0301' in row for row in self.ledger._operation_rows))

    def test_same_bytes_wrong_storage_type_and_invalid_text_on_either_scan(self):
        for table, where in [('records', "id='artifact:other'"),
                             ('operations', "result_ref='artifact:other'")]:
            for value in ("CAST(x'ff' AS TEXT)", "CAST(x'6100c0af' AS TEXT)",
                          "CAST(x'eda080' AS TEXT)", "CAST(data AS BLOB)"):
                original, = self.db.execute(f"SELECT data FROM {table} WHERE {where}").fetchone()
                try:
                    with self.subTest(table=table, value=value):
                        self.assertEqual(self.db.execute(
                            f"UPDATE {table} SET data={value} WHERE {where}").rowcount, 1)
                        # Compare the warm scan and a fresh full validation, including error details.
                        failures = []
                        for _ in range(2):
                            with self.assertRaises(LedgerError) as caught:
                                self.read()
                            error = caught.exception
                            self.assertEqual((error.code, error.commit_state),
                                             ('INTEGRITY_FAILURE', 'not_applicable'))
                            failures.append((error.message, error.details))
                            self.assertIsNone(self.ledger._operation_rows)
                            self.released()
                        self.assertEqual(*failures)
                finally:
                    self.assertEqual(self.db.execute(
                        f"UPDATE {table} SET data=? WHERE {where}", (original,)).rowcount, 1)
                    self.assertEqual(self.read(), self.expected)

    def test_row_changes_restore_original_decoder_before_full_validation(self):
        first = self.ledger._operation_rows
        for table, where in [('records', "id='artifact:other'"),
                             ('operations', "result_ref='artifact:other'")]:
            self.db.execute(f"UPDATE {table} SET data=data||' ' WHERE {where}")
            observed = []
            real = self.sql.metadata
            def metadata(*args):
                observed.append(self.db.text_factory)
                return real(*args)
            with patch.object(self.sql, 'metadata', metadata):
                self.assertEqual(self.read(), self.expected)
                self.assertEqual(self.read(), self.expected)
            self.assertEqual(observed, [store._sql_text])
            self.assertNotEqual(self.ledger._operation_rows, first)
            first = self.ledger._operation_rows
            self.released()

    def test_interruption_at_first_and_last_rows_and_failed_sql(self):
        count = len(self.ledger._operation_rows)
        for position in (1, count):
            calls = []
            def stop():
                calls.append(1)
                if len(calls) == position:
                    raise KeyboardInterrupt
            with self.subTest(position=position), patch.object(store, 'checkpoint', stop):
                with self.assertRaises(KeyboardInterrupt):
                    self.read()
            self.assertEqual(len(calls), position)
            self.assertIsNone(self.ledger._operation_rows)
            self.released()
            self.assertEqual(self.read(), self.expected)
        for query in (store._RECORD_ROWS, store._OPERATION_ROWS):
            real = self.sql.execute
            def interrupt(sql, *args):
                if sql == query:
                    raise sqlite3.OperationalError("forced read error")
                return real(sql, *args)
            with patch.object(self.sql, 'execute', interrupt), self.assertRaises(LedgerError) as caught:
                self.read()
            self.assertEqual((caught.exception.code, caught.exception.commit_state), ('IO_ERROR', 'not_applicable'))
            self.assertIsNone(self.ledger._operation_rows)
            self.released()
            self.assertEqual(self.read(), self.expected)

    def test_failure_traceback_cannot_hold_an_active_statement(self):
        changed = "UPDATE operations SET data=CAST(x'6100ff' AS TEXT) WHERE result_ref='artifact:other'"
        self.assertEqual(self.db.execute(changed).rowcount, 1)
        held = []
        for decoder in (str, bytes.decode):
            with patch.object(store, '_comparison_decoder', return_value=decoder):
                try:
                    self.sql.matches_metadata(self.ledger._operation_rows)
                except LedgerError as error:
                    self.assertEqual(error.code, 'INTEGRITY_FAILURE')
                    held.append(error)
                else:
                    self.fail("failed scan accepted changed text")
                self.assertIsNotNone(held[-1].__traceback__)
                self.released()
        self.assertEqual(len(held), 2)

    def test_all_eight_columns_native_and_explicit(self):
        # Independent tables keep constraints and key collisions out of the comparison.
        with closing(sqlite3.connect(':memory:', isolation_level=None)) as db:
            reader = store.SQLiteStore(db)
            columns = {'records': ['id', 'kind', 'data'],
                       'operations': ['scope', 'kind', 'key', 'result_ref', 'data']}
            sample = []
            for table, names in columns.items():
                db.execute(f"CREATE TABLE {table} ({','.join(names)})")
                row = tuple(f'{name}工😀\x00e\u0301' for name in names)
                db.execute(f"INSERT INTO {table} VALUES ({','.join('?' for _ in names)})", row)
                sample.append(row)
            for decoder in (str, bytes.decode):
                with patch.object(store, '_comparison_decoder', return_value=decoder):
                    for table, names in columns.items():
                        for name in names:
                            for value in ("CAST(x'c0af' AS TEXT)", "CAST(x'00ff' AS TEXT)", "CAST(x'eda080' AS TEXT)",
                                          f"CAST({name} AS BLOB)", "NULL", "7"):
                                with self.subTest(column=(table, name), value=value, decoder=decoder):
                                    db.execute('BEGIN')
                                    try:
                                        db.execute(f'UPDATE {table} SET {name}={value}')
                                        if 'AS TEXT' in value:
                                            with self.assertRaises(LedgerError) as caught:
                                                reader.matches_metadata(sample)
                                            self.assertEqual(caught.exception.code, 'INTEGRITY_FAILURE')
                                            self.assertEqual(caught.exception.message, 'Stored SQL text is not valid UTF-8.')
                                        else:
                                            self.assertFalse(reader.matches_metadata(sample))
                                        self.assertIs(db.text_factory, store._sql_text)
                                    finally:
                                        db.rollback()
                                    self.assertTrue(reader.matches_metadata(sample))

    def test_lookalike_fetch_errors_are_not_corruption(self):
        msg = "Could not decode to UTF-8 column 'data' with text 'example'"
        with closing(self.db.cursor()) as rows:
            for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_INTERRUPT):
                error = sqlite3.OperationalError(msg)
                error.sqlite_errorcode = code
                self.assertFalse(store._native_text_failure(error, rows))
            self.assertFalse(store._native_text_failure(sqlite3.OperationalError('read failed'), rows))
            rows.row_factory = lambda cursor, row: row
            self.assertFalse(store._native_text_failure(sqlite3.OperationalError(msg), rows))
        for owner, name in ((self.sql, 'execute'), (store, 'checkpoint')):
            real = getattr(owner, name)
            def fail(*args):
                if name == 'checkpoint' or args[0] == store._OPERATION_ROWS:
                    raise sqlite3.OperationalError(msg)
                return real(*args)
            with patch.object(owner, name, fail), self.assertRaises(LedgerError) as caught:
                self.read()
            self.assertEqual((caught.exception.code, caught.exception.commit_state), ('IO_ERROR', 'not_applicable'))
            self.released()
            self.assertEqual(self.read(), self.expected)

    def test_custom_row_factory_and_portable_fallback(self):
        self.db.row_factory = lambda cursor, row: row
        try:
            self.assertIs(store._comparison_decoder(self.db), bytes.decode)
            self.assertEqual(self.read(), self.expected)
        finally:
            self.db.row_factory = None
        for version in [(3, 11, 0), (3, 13, 0)]:
            with patch.object(store.sys, 'version_info', version):
                self.assertIs(store._comparison_decoder(self.db), bytes.decode)
                self.assertEqual(self.read(), self.expected)
        self.released()

    def test_nondefault_decoder_is_preserved(self):
        seen = []
        def custom(raw):
            seen.append(raw)
            return store._sql_text(raw)
        self.db.text_factory = custom
        try:
            self.assertTrue(self.sql.matches_metadata(self.ledger._operation_rows))
            self.assertIs(self.db.text_factory, custom)
            self.assertEqual(len(seen), sum(len(row) for row in self.ledger._operation_rows))
        finally:
            self.db.text_factory = store._sql_text
        self.released()
