"""Show the new tests fail at the intended assertions on old and altered code."""
import inspect
import json
import textwrap
import unittest
from unittest.mock import patch

from infra_artifact_ledger import sqlite_store
from test_receipt_decoding import ReceiptDecodingTests


def run():
    store = sqlite_store.SQLiteStore
    source = inspect.getsource(store.matches_metadata)
    before = inspect.getmodule(store)
    cases = [
        ('builtin', 'if factory is not _sql_text or decoder is not str or not _native_text_failure(error, rows):',
         'if True:', 'test_same_bytes_wrong_storage_type_and_invalid_text_on_either_scan',
         'IO_ERROR', 6),
        ('leak', 'self.connection.text_factory = factory',
         'pass', 'test_row_changes_restore_original_decoder_before_full_validation', '_sql_text', 1),
        ('unchecked', 'if row != next(expected, end):',
         'if row != next(expected, end) and False:', 'test_row_changes_restore_original_decoder_before_full_validation', 'Lists differ: []', 1),
    ]
    result = {}
    for label, original, other, method, message, count in cases:
        assert source.count(original)==1
        changed = {}
        namespace = vars(before).copy()
        if label == 'builtin':
            namespace['_comparison_decoder'] = lambda connection: str
        exec(textwrap.dedent(source.replace(original, other)), namespace, changed)
        with patch.object(store,'matches_metadata', changed['matches_metadata']):
            failures = unittest.TestResult()
            ReceiptDecodingTests(method).run(failures)
        assert failures.testsRun==1 and not failures.errors and not failures.skipped
        assert len(failures.failures)==count,(label,len(failures.failures))
        for test, record in failures.failures:
            assert method in test.id() and 'AssertionError' in record and message in record, (label,record[-260:])
        result[label] = count
    # A traceback can own the cursor until long after the failed lookup.
    # Force the affected path and require the independent writer to see BUSY.
    key = "with owned(self.execute(query), sqlite3.Cursor.close) as rows:"
    assert source.count(key) == 1
    no_close = source.replace(key, "with owned(self.execute(query), lambda _: None) as rows:")
    changed = {}
    exec(textwrap.dedent(no_close), vars(before).copy(), changed)
    method = 'test_failure_traceback_cannot_hold_an_active_statement'
    with patch.object(store, 'matches_metadata', changed['matches_metadata']):
        failures = unittest.TestResult()
        ReceiptDecodingTests(method).run(failures)
    assert failures.testsRun == 1 and not failures.failures and not failures.skipped
    (test, record), = failures.errors
    assert method in test.id() and "peer.execute('BEGIN EXCLUSIVE')" in record
    assert 'sqlite3.OperationalError: database is locked' in record
    result['held_cursor'] = 1
    return result


if __name__=='__main__':
    if not __debug__:
        raise SystemExit('Requires assertions')
    print(json.dumps(run()))
