"""Read failures keep their classification and metadata keeps its row binding."""

from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger
from acceptance_helpers import ARTIFACT, SCOPE, append, create, encode


class ReadIntegrityTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.path = Path(self.directory.name) / "ledger.sqlite"
        self.ledger = initialize(self.path)
        self.ledger.execute(encode(create()))

    def tearDown(self):
        self.ledger.close()
        self.directory.cleanup()

    def assert_error(self, code, callback):
        with self.assertRaises(LedgerError) as failure:
            callback()
        self.assertEqual((failure.exception.code, failure.exception.commit_state),
                         (code, "not_applicable"))
        self.assertFalse(self.ledger._store.connection.in_transaction)
        return failure.exception

    def test_verify_real_exclusive_lock_is_busy_and_does_not_claim_corruption(self):
        before = self.ledger.verify()
        blocker = sqlite3.connect(self.path, isolation_level=None)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            self.assert_error("BUSY", self.ledger.verify)
        finally:
            blocker.rollback()
            blocker.close()
        self.assertEqual(self.ledger.verify(), before)

    def test_verify_metadata_read_failures_keep_sqlite_classification(self):
        for sqlite_code, expected in ((sqlite3.SQLITE_BUSY, "BUSY"),
                                      (sqlite3.SQLITE_LOCKED, "BUSY"),
                                      (sqlite3.SQLITE_IOERR_READ, "IO_ERROR"),
                                      (sqlite3.SQLITE_CORRUPT, "INTEGRITY_FAILURE")):
            error = sqlite3.OperationalError("injected metadata read failure")
            error.sqlite_errorcode = sqlite_code
            with self.subTest(sqlite_code=sqlite_code), \
                    patch.object(self.ledger._store, "metadata", side_effect=error):
                public = self.assert_error(expected, self.ledger.verify)
            if expected == "INTEGRITY_FAILURE":
                self.assertEqual(set(public.details), {"failures", "truncated"})
                self.assertEqual(public.details["failures"][0]["location"], "metadata")
                self.assertFalse(public.details["truncated"])

    def test_broken_metadata_does_not_hide_damage_to_another_blob(self):
        for suffix in ("good", "bad", "last"):
            request, payloads = append(suffix, b"report")
            self.ledger.execute(encode(request), payloads=payloads)
        store = self.ledger._store
        store.execute("UPDATE payloads SET data=? WHERE blob_ref='blob:quarterly-last'", (b"broken",))
        for statement in (
            "UPDATE operations SET data='{' WHERE kind='create_artifact'",
            "UPDATE records SET data=CAST(x'ff' AS TEXT) WHERE id='blob:quarterly-bad'",
            "INSERT INTO records VALUES(CAST(x'ff' AS TEXT),'blob','{}')",
            "INSERT INTO records VALUES(x'616263','blob','{}')",
        ):
            with self.subTest(statement=statement):
                # Each corrupt case starts with the same independently damaged payload.
                original = self.path.read_bytes()
                store.execute(statement)
                before = self.path.read_bytes()
                try:
                    with patch.object(self.ledger, "_blob", wraps=self.ledger._blob) as checked:
                        error = self.assert_error("INTEGRITY_FAILURE", self.ledger.verify)
                    locations = {item["location"] for item in error.details["failures"]}
                    self.assertIn("metadata", locations)
                    self.assertIn("blob:quarterly-last", locations)
                    self.assertNotIn("blob:quarterly-good", locations)
                    self.assertFalse(error.details["truncated"])
                    self.assertIn("blob:quarterly-good", [call.args[0]["blob_ref"] for call in checked.call_args_list])
                    self.assertEqual(self.path.read_bytes(), before)
                finally:
                    self.ledger.close()
                    self.path.write_bytes(original)
                    self.ledger = open_ledger(self.path)
                    store = self.ledger._store

    def test_metadata_failure_keeps_the_report_limit_and_finishes_scanning(self):
        for index in range(101):
            request, payloads = append(str(index), b"x")
            self.ledger.execute(encode(request), payloads=payloads)
        store = self.ledger._store
        store.execute("UPDATE operations SET data='{' WHERE kind='create_artifact'")
        store.execute("UPDATE payloads SET data=x'00'")
        for intact, truncated in ((2, False), (0, True)):
            with self.subTest(intact=intact):
                store.execute("UPDATE payloads SET data=CASE WHEN rowid<=? THEN x'78' ELSE x'00' END",
                              (intact,))
                before = self.path.read_bytes()
                with patch.object(self.ledger, "_blob", wraps=self.ledger._blob) as checked:
                    error = self.assert_error("INTEGRITY_FAILURE", self.ledger.verify)
                self.assertEqual(checked.call_count, 101)
                self.assertEqual(len(error.details["failures"]), 100)
                self.assertIs(error.details["truncated"], truncated)
                self.assertEqual(self.path.read_bytes(), before)

    def test_metadata_failure_does_not_mask_later_io_or_lock_errors(self):
        request, payloads = append("v1", b"report")
        self.ledger.execute(encode(request), payloads=payloads)
        self.ledger._store.execute("UPDATE operations SET data='{'")
        for native, code in ((sqlite3.SQLITE_IOERR_READ, "IO_ERROR"), (sqlite3.SQLITE_BUSY, "BUSY")):
            error = sqlite3.OperationalError("payload read failed")
            error.sqlite_errorcode = native
            with self.subTest(code=code), patch.object(self.ledger, "_blob", side_effect=error):
                self.assert_error(code, self.ledger.verify)
        self.assertEqual(self.ledger.read_blob("blob:quarterly-v1"), b"report")

    def test_verify_corrupt_json_still_has_integrity_failure_details(self):
        self.ledger._store.execute("UPDATE records SET data='{' WHERE id=?", (ARTIFACT,))
        error = self.assert_error("INTEGRITY_FAILURE", self.ledger.verify)
        self.assertEqual(set(error.details), {"failures", "truncated"})
        self.assertFalse(error.details["truncated"])

    def check_verify_later_read_errors(self, seam, location):
        request, payloads = append("v1", b"report")
        self.ledger.execute(encode(request), payloads=payloads)
        for sqlite_code, expected in ((sqlite3.SQLITE_BUSY, "BUSY"),
                                      (sqlite3.SQLITE_IOERR_READ, "IO_ERROR"),
                                      (sqlite3.SQLITE_CORRUPT, "INTEGRITY_FAILURE")):
            error = sqlite3.DatabaseError("injected later read failure")
            error.sqlite_errorcode = sqlite_code
            with self.subTest(sqlite_code=sqlite_code), \
                    patch.object(self.ledger, seam, side_effect=error):
                public = self.assert_error(expected, self.ledger.verify)
            if expected == "INTEGRITY_FAILURE":
                self.assertIsInstance(public.details, dict)
                self.assertEqual(set(public.details), {"failures", "truncated"})
                self.assertEqual(len(public.details["failures"]), 1)
                self.assertEqual(public.details["failures"][0]["location"], location)
                self.assertFalse(public.details["truncated"])
        for code in ("BUSY", "IO_ERROR"):
            with self.subTest(public_error=code), patch.object(
                self.ledger, seam, side_effect=LedgerError(code, "injected public read failure")
            ):
                self.assert_error(code, self.ledger.verify)

    def test_verify_index_read_errors_keep_classification_and_failure_shape(self):
        self.check_verify_later_read_errors("_verify_indexes", "indexes")

    def test_verify_payload_read_errors_keep_classification_and_failure_shape(self):
        self.check_verify_later_read_errors("_blob", "blob:quarterly-v1")

    def test_verify_invalid_blob_metadata_remains_a_stored_integrity_failure(self):
        request, payloads = append("v1", b"report")
        self.ledger.execute(encode(request), payloads=payloads)
        record = dict(request["body"]["blobs"][0], byte_length=-1)
        self.ledger._store.execute("UPDATE records SET data=? WHERE id=?",
                                   (encode(record).decode("utf-8"), record["blob_ref"]))
        error = self.assert_error("INTEGRITY_FAILURE", self.ledger.verify)
        self.assertEqual(set(error.details), {"failures", "truncated"})
        self.assertEqual({failure["location"] for failure in error.details["failures"]},
                         {"metadata", "blob:quarterly-v1"})

    def test_history_rejects_permuted_version_bodies_instead_of_wrong_order(self):
        for suffix in ("first", "second"):
            request, payloads = append(suffix, b"report")
            self.ledger.execute(encode(request), payloads=payloads)
        rows = list(self.ledger._store.execute(
            "SELECT id,data FROM records WHERE kind='version' ORDER BY id"
        ))
        self.ledger._store.begin(write=True)
        for index, (identity, _) in enumerate(rows):
            self.ledger._store.execute("UPDATE records SET data=? WHERE id=?",
                                       (rows[1-index][1], identity))
        self.ledger._store.commit()
        self.assert_error("INTEGRITY_FAILURE", lambda: self.ledger.get_history(ARTIFACT))

    def test_operation_query_rejects_result_index_disagreement(self):
        self.ledger.execute(encode(create("artifact:other", "create-other")))
        self.ledger._store.execute(
            "UPDATE operations SET result_ref='artifact:other' WHERE key='create-quarterly'"
        )
        self.assert_error("INTEGRITY_FAILURE", lambda: self.ledger.get_operation(
            SCOPE, "create_artifact", "create-quarterly"
        ))

    def test_identical_content_does_not_replace_a_version_or_create_read_receipts(self):
        data = b"Main hall closed. Annex open."
        for suffix, parents in (("v1", []), ("v2", ["version:quarterly-v1"])):
            request, payloads = append(suffix, data, parents)
            self.ledger.execute(encode(request), payloads=payloads)

        before = self.ledger.verify()
        self.assertEqual(before["counts"]["idempotency_records"], 3)
        for suffix in ("v2", "v1"):
            operation = self.ledger.get_operation(SCOPE, "append_version", "append-" + suffix)
            version_id = "version:quarterly-" + suffix
            self.assertEqual(operation["idempotency_record"]["result_ref"], version_id)
            version = self.ledger.get_record("version", version_id)
            self.assertEqual(operation["result"], version)
            self.assertEqual(version["version_id"], version_id)
            self.assertEqual(version["artifact_id"], ARTIFACT)
            self.assertEqual(version["content_root_ref"], "root:quarterly-" + suffix)
            root = self.ledger.get_record("content_root", version["content_root_ref"])
            self.assertEqual(root["kind"], "blob")
            self.assertEqual(root["blob_ref"], "blob:quarterly-" + suffix)
            self.assertEqual(self.ledger.read_blob(root["blob_ref"]), data)
        self.assert_error("INVALID_INPUT", lambda: self.ledger.get_operation(
            SCOPE, "read_blob", "append-v1"
        ))
        self.assertEqual(self.ledger.verify(), before)

        # The other Blob still matches the digest. Only the original reference is valid.
        original = self.ledger.get_operation(SCOPE, "append_version", "append-v1")
        self.ledger._store.execute("UPDATE payloads SET data=? WHERE blob_ref=?",
                                   (b"?" * len(data), "blob:quarterly-v1"))
        self.assertEqual(self.ledger.read_blob("blob:quarterly-v2"), data)
        self.assert_error("INTEGRITY_FAILURE", lambda: self.ledger.read_blob("blob:quarterly-v1"))
        self.assertEqual(self.ledger.get_operation(SCOPE, "append_version", "append-v1"), original)

    def test_metadata_queries_remain_available_when_only_payload_is_corrupt(self):
        request, payloads = append("v1", b"report")
        self.ledger.execute(encode(request), payloads=payloads)
        expected_history = self.ledger.get_history(ARTIFACT)
        expected_operation = self.ledger.get_operation(SCOPE, "append_version", "append-v1")
        self.ledger._store.execute("UPDATE payloads SET data=?", (b"broken",))
        self.assertEqual(self.ledger.get_history(ARTIFACT), expected_history)
        self.assertEqual(self.ledger.get_record("version", "version:quarterly-v1"),
                         expected_operation["result"])
        self.assertEqual(self.ledger.get_operation(SCOPE, "append_version", "append-v1"),
                         expected_operation)
        self.assert_error("INTEGRITY_FAILURE", lambda: self.ledger.read_blob("blob:quarterly-v1"))

    def test_invalid_utf8_sql_text_is_stored_corruption_not_io_failure(self):
        self.ledger._store.execute("UPDATE records SET data=CAST(x'ff' AS TEXT) WHERE id=?", (ARTIFACT,))
        for operation in (lambda: self.ledger.get_record("artifact", ARTIFACT),
                          lambda: self.ledger.get_history(ARTIFACT),
                          self.ledger.verify, self.ledger.export_bundle):
            with self.subTest(operation=operation):
                self.assert_error("INTEGRITY_FAILURE", operation)

    def test_nonbinary_payload_is_rejected_before_fetching_its_data(self):
        request, payloads = append("v1", b"report")
        self.ledger.execute(encode(request), payloads=payloads)
        for expression in ("CAST(x'00ffff' AS TEXT)", "17", "1.25"):
            self.ledger._store.execute("UPDATE payloads SET data=" + expression)
            statements = []
            self.ledger._store.connection.set_trace_callback(statements.append)
            try:
                with self.subTest(expression=expression):
                    self.assert_error("INTEGRITY_FAILURE", lambda: self.ledger.read_blob("blob:quarterly-v1"))
                    error = self.assert_error("INTEGRITY_FAILURE", self.ledger.verify)
                    self.assertEqual(set(error.details), {"failures", "truncated"})
            finally:
                self.ledger._store.connection.set_trace_callback(None)
            self.assertFalse(any(statement.startswith("SELECT data FROM payloads")
                                 for statement in statements),
                             "Nonbinary payloads must be rejected before fetching their contents")


if __name__ == "__main__":
    unittest.main()
