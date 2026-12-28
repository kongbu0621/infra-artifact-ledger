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
        ('builtin', 'self.connection.text_factory = bytes.decode',
         'self.connection.text_factory = str', 'test_same_bytes_wrong_storage_type_and_invalid_text_on_either_scan',
         'IO_ERROR', 6),
        ('leak', 'self.connection.text_factory = factory',
         'pass', 'test_row_changes_restore_original_decoder_before_full_validation', 'decode', 1),
        ('unchecked', 'if row != next(expected, None):',
         'if row != next(expected, None) and False:', 'test_row_changes_restore_original_decoder_before_full_validation', 'Lists differ: []', 1),
    ]
    result = {}
    for label, original, other, method, message, count in cases:
        assert source.count(original)==1
        changed = {}
        exec(textwrap.dedent(source.replace(original, other)), vars(before).copy(), changed)
        with patch.object(store,'matches_metadata', changed['matches_metadata']):
            failures = unittest.TestResult()
            ReceiptDecodingTests(method).run(failures)
        assert failures.testsRun==1 and not failures.errors and not failures.skipped
        assert len(failures.failures)==count,(label,len(failures.failures))
        for test, record in failures.failures:
            assert method in test.id() and 'AssertionError' in record and message in record, (label,record[-260:])
        result[label] = count
    return result


if __name__=='__main__':
    if not __debug__:
        raise SystemExit('Requires assertions')
    print(json.dumps(run()))
