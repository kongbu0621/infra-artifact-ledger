"""Independent review regressions for publication, format and cleanup boundaries."""

from pathlib import Path
import os
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger
from infra_artifact_ledger import sqlite_store
from acceptance_helpers import ARTIFACT, SCOPE, create, encode


class StorageBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.path = self.root / "ledger.sqlite"

    def tearDown(self):
        self.directory.cleanup()

    def assert_error(self, code, callback):
        with self.assertRaises(LedgerError) as failure:
            callback()
        self.assertEqual((failure.exception.code, failure.exception.commit_state),
                         (code, "not_applicable"))
        return failure.exception

    def assert_no_staging(self):
        self.assertFalse(any(path.name.startswith(".artifact-ledger-init-")
                             for path in self.root.iterdir()))

    def unrelated_database(self, path):
        connection = sqlite3.connect(path)
        try:
            connection.execute("CREATE TABLE unrelated (value TEXT)")
            connection.execute("INSERT INTO unrelated VALUES ('keep')")
            connection.commit()
            self.assertEqual(connection.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        finally:
            connection.close()

    def test_competing_target_before_publication_is_untouched(self):
        real_link = os.link
        captured = {}

        def competitor(source, target, **options):
            # Initialization has already built its own complete database, but
            # a different file reaches the public target before publication.
            self.unrelated_database(self.path)
            captured["bytes"] = self.path.read_bytes()
            return real_link(source, target, **options)

        with patch.object(sqlite_store.os, "link", side_effect=competitor):
            self.assert_error("IDENTITY_CONFLICT", lambda: initialize(self.path))
        self.assertEqual(self.path.read_bytes(), captured["bytes"])
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
            self.assertEqual(connection.execute("PRAGMA application_id").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall(),
                             [("unrelated",)])
        self.assert_no_staging()

    def test_existing_dangling_symlink_is_never_replaced(self):
        self.path.symlink_to(self.root / "missing.sqlite")
        self.assert_error("IDENTITY_CONFLICT", lambda: initialize(self.path))
        self.assertTrue(self.path.is_symlink())
        self.assertFalse((self.root / "missing.sqlite").exists())
        self.assert_no_staging()

    def test_open_under_real_exclusive_lock_is_busy_not_corruption(self):
        initialize(self.path).close()
        before = self.path.read_bytes()
        blocker = sqlite3.connect(self.path, isolation_level=None)
        try:
            blocker.execute("BEGIN EXCLUSIVE")
            self.assert_error("BUSY", lambda: open_ledger(self.path))
        finally:
            blocker.rollback()
            blocker.close()
        self.assertEqual(self.path.read_bytes(), before)
        with open_ledger(self.path) as ledger:
            self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)

    def test_format_read_io_and_locked_errors_keep_their_classification(self):
        initialize(self.path).close()
        original = sqlite_store.SQLiteStore.execute
        for sqlite_code, expected in ((sqlite3.SQLITE_IOERR_READ, "IO_ERROR"),
                                      (sqlite3.SQLITE_LOCKED, "BUSY")):
            error = sqlite3.OperationalError("injected format read failure")
            error.sqlite_errorcode = sqlite_code

            def fail_read(store, sql, parameters=()):
                if sql == "PRAGMA user_version":
                    raise error
                return original(store, sql, parameters)

            with self.subTest(sqlite_code=sqlite_code), \
                    patch.object(sqlite_store.SQLiteStore, "execute", fail_read):
                self.assert_error(expected, lambda: open_ledger(self.path))

    def test_non_sqlite_bytes_still_report_integrity_failure(self):
        contents = b"not a SQLite database" * 128
        self.path.write_bytes(contents)
        self.assert_error("INTEGRITY_FAILURE", lambda: open_ledger(self.path))
        self.assertEqual(self.path.read_bytes(), contents)

    def test_existing_sqlite_sidecars_reserve_an_absent_database_target(self):
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(sidecar=suffix):
                sidecar = Path(str(self.path) + suffix)
                sidecar.write_bytes(b"existing SQLite recovery data")
                self.assert_error("IDENTITY_CONFLICT", lambda: initialize(self.path))
                self.assertFalse(self.path.exists())
                self.assertEqual(sidecar.read_bytes(), b"existing SQLite recovery data")
                sidecar.unlink()
        self.assert_no_staging()

    def test_sidecar_appearing_during_build_is_rejected_before_publication(self):
        commit = sqlite_store.SQLiteStore.commit
        sidecar = Path(str(self.path) + "-wal")

        def commit_then_sidecar(store):
            commit(store)
            sidecar.write_bytes(b"recovery file arrived during initialization")

        with patch.object(sqlite_store.SQLiteStore, "commit", commit_then_sidecar):
            self.assert_error("IDENTITY_CONFLICT", lambda: initialize(self.path))
        self.assertFalse(self.path.exists())
        self.assertEqual(sidecar.read_bytes(), b"recovery file arrived during initialization")
        self.assert_no_staging()

    def test_real_hot_journal_is_preserved_without_attempting_recovery(self):
        donor = self.root / "donor.sqlite"
        with initialize(donor) as ledger:
            ledger.execute(encode(create()))
        connection = sqlite3.connect(donor, isolation_level=None)
        try:
            connection.execute("PRAGMA cache_size=1")
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("UPDATE records SET data=data || zeroblob(100000)")
            hot_journal = Path(str(donor) + "-journal").read_bytes()
            self.assertEqual(hot_journal[:8], bytes.fromhex("d9d505f920a163d7"))
            sidecar = Path(str(self.path) + "-journal")
            sidecar.write_bytes(hot_journal)
        finally:
            connection.execute("ROLLBACK")
            connection.close()
        self.assert_error("IDENTITY_CONFLICT", lambda: initialize(self.path))
        self.assertFalse(self.path.exists())
        self.assertEqual(sidecar.read_bytes(), hot_journal)
        self.assert_no_staging()

    def test_replaced_private_stage_is_neither_published_nor_cleaned_up(self):
        connect = sqlite3.connect
        sync = sqlite_store._fsync_directory
        for phase in ("built", "published"):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory(dir=self.root) as folder:
                root = Path(folder)
                path, other = root / "new", root / "existing"
                with initialize(other) as ledger:
                    ledger.execute(encode(create()))
                image = other.read_bytes()
                replaced = []

                def swap():
                    stage, = root.glob(".artifact-ledger-init-*/ledger.sqlite")
                    other.replace(stage)
                    replaced.append(stage)

                class SwapOnClose(sqlite3.Connection):
                    def close(self):
                        super().close()
                        swap()

                def build(database, *args, **kwargs):
                    if ".artifact-ledger-init-" in str(database):
                        kwargs["factory"] = SwapOnClose
                    return connect(database, *args, **kwargs)

                def after_publish(directory):
                    sync(directory)
                    swap()

                hook = (patch.object(sqlite3, "connect", side_effect=build) if phase == "built"
                        else patch.object(sqlite_store, "_fsync_directory", side_effect=after_publish))
                with hook:
                    self.assert_error("IO_ERROR", lambda: initialize(path).close())
                self.assertEqual(len(replaced), 1)
                self.assertEqual(replaced[0].read_bytes(), image)
                self.assertEqual(path.exists(), phase == "published")
                if path.exists():
                    with open_ledger(path) as ledger:
                        self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)

    def test_unreadable_sidecar_name_is_not_a_free_target(self):
        inspect = os.lstat
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                target = self.root / ("check" + suffix)

                def fail(path, *args, **kwargs):
                    if os.fspath(path) == str(target) + suffix:
                        raise PermissionError("cannot check recovery file")
                    return inspect(path, *args, **kwargs)

                with patch.object(os, "lstat", side_effect=fail):
                    self.assert_error("IO_ERROR", lambda: initialize(target).close())
                self.assertFalse(target.exists())
                self.assert_no_staging()

    def test_replacement_at_sqlite_reopen_keeps_hot_journal(self):
        donor = self.root / "donor"
        replacement = self.root / "other"
        sidecar = Path(str(self.path) + "-journal")
        with initialize(donor) as ledger:
            ledger.execute(encode(create()))
        db = sqlite3.connect(donor, isolation_level=None)
        try:
            db.execute("PRAGMA cache_size=1")
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE records SET data=zeroblob(100000)")
            hot = Path(str(donor) + "-journal").read_bytes()
            self.assertEqual(hot[:8], bytes.fromhex("d9d505f920a163d7"))
            image = donor.read_bytes()
        finally:
            db.close()
        replacement.write_bytes(image)
        connect = sqlite3.connect
        opened = []

        def replace(database, *args, **kwargs):
            if str(database) != self.path.as_uri() + "?mode=rw":
                return connect(database, *args, **kwargs)
            replacement.replace(self.path)
            sidecar.write_bytes(hot)
            opened.append(connect(database, *args, **kwargs))
            return opened[-1]

        with patch.object(sqlite3, "connect", side_effect=replace):
            self.assert_error("IO_ERROR", lambda: initialize(self.path).close())
        self.assertEqual(len(opened), 1)
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")
        self.assertTrue(sidecar.exists(), "reopened a different database and consumed its journal")
        self.assertEqual(sidecar.read_bytes(), hot)
        self.assertEqual(self.path.read_bytes(), image)
        self.assert_no_staging()

    def test_legitimate_writer_journal_after_publication_is_not_removed(self):
        sync = sqlite_store._fsync_directory
        ready, release = threading.Event(), threading.Event()
        results, threads = [], []

        def write():
            try:
                with open_ledger(self.path) as ledger:
                    commit = ledger._store.commit

                    def pause_before_commit():
                        ready.set()
                        if not release.wait(5):
                            raise TimeoutError("initializer did not release the writer")
                        commit()

                    with patch.object(ledger._store, "commit", side_effect=pause_before_commit):
                        results.append(ledger.execute(encode(create())))
            except BaseException as error:
                results.append(error)
                ready.set()

        def start_writer(directory):
            sync(directory)
            thread = threading.Thread(target=write)
            threads.append(thread)
            thread.start()
            self.assertTrue(ready.wait(5))
            self.assertTrue(Path(str(self.path) + "-journal").exists())

        try:
            with patch.object(sqlite_store, "_fsync_directory", side_effect=start_writer):
                with initialize(self.path) as ledger:
                    self.assertTrue(Path(str(self.path) + "-journal").exists())
                    self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
        finally:
            release.set()
            for thread in threads:
                thread.join(5)
                self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 1)
        self.assertIsInstance(results[0], dict)
        self.assertEqual(results[0]["status"], "COMMITTED")

    def test_build_failure_does_not_publish_partial_database(self):
        with patch.object(sqlite_store.SQLiteStore, "commit", side_effect=OSError("commit failure")):
            self.assert_error("IO_ERROR", lambda: initialize(self.path))
        self.assertFalse(self.path.exists())
        self.assert_no_staging()

    def test_directory_sync_failure_preserves_complete_published_database(self):
        with patch.object(sqlite_store, "_fsync_directory", side_effect=OSError("directory sync failure")):
            self.assert_error("IO_ERROR", lambda: initialize(self.path))
        self.assertTrue(self.path.exists())
        with open_ledger(self.path) as ledger:
            self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
            self.assertEqual(ledger.execute(encode(create()))["status"], "COMMITTED")
        self.assert_no_staging()

    def test_reopen_failure_preserves_complete_published_database(self):
        real_connect = sqlite3.connect

        def fail_public_reopen(database, *args, **kwargs):
            if str(database) == self.path.as_uri() + "?mode=rw":
                raise OSError("reopen failure")
            return real_connect(database, *args, **kwargs)

        with patch.object(sqlite_store.sqlite3, "connect", side_effect=fail_public_reopen):
            self.assert_error("IO_ERROR", lambda: initialize(self.path))
        with open_ledger(self.path) as ledger:
            self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
        self.assert_no_staging()

    def test_replacement_after_publication_is_not_opened_or_deleted(self):
        replacement = self.root / "replacement.sqlite"
        self.unrelated_database(replacement)
        before = replacement.read_bytes()

        def replace_after_publish(directory):
            os.replace(replacement, self.path)

        with patch.object(sqlite_store, "_fsync_directory", side_effect=replace_after_publish):
            self.assert_error("IO_ERROR", lambda: initialize(self.path))
        self.assertEqual(self.path.read_bytes(), before)
        self.assert_no_staging()

    def test_cleanup_failure_does_not_replace_publication_conflict(self):
        real_link = os.link
        cleanup = Path.rmdir

        def competitor(source, target, **options):
            self.path.write_bytes(b"other owner's file")
            return real_link(source, target, **options)

        def cleanup_then_fail(temporary):
            cleanup(temporary)
            raise OSError("cleanup failure")

        with patch.object(sqlite_store.os, "link", side_effect=competitor), \
                patch.object(Path, "rmdir", cleanup_then_fail):
            self.assert_error("IDENTITY_CONFLICT", lambda: initialize(self.path))
        self.assertEqual(self.path.read_bytes(), b"other owner's file")
        self.assert_no_staging()

    def test_cleanup_failure_after_publication_preserves_complete_target(self):
        cleanup = Path.rmdir

        def cleanup_then_fail(temporary):
            cleanup(temporary)
            raise OSError("cleanup failure")

        with patch.object(Path, "rmdir", cleanup_then_fail):
            self.assert_error("IO_ERROR", lambda: initialize(self.path))
        with open_ledger(self.path) as ledger:
            self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
        self.assert_no_staging()

    def test_connection_close_failure_does_not_replace_original_format_error(self):
        initialize(self.path).close()
        with sqlite3.connect(self.path) as connection:
            connection.execute("CREATE VIEW unexpected AS SELECT * FROM records")
        real_connect = sqlite3.connect

        class CloseFailureConnection(sqlite3.Connection):
            def close(self):
                super().close()
                raise OSError("close failure")

        def connect(database, *args, **kwargs):
            kwargs["factory"] = CloseFailureConnection
            return real_connect(database, *args, **kwargs)

        with patch.object(sqlite_store.sqlite3, "connect", side_effect=connect):
            self.assert_error("UNSUPPORTED_VERSION", lambda: open_ledger(self.path))

    def test_stage_close_failure_does_not_replace_original_build_error(self):
        real_connect = sqlite3.connect

        class CloseFailureConnection(sqlite3.Connection):
            def close(self):
                super().close()
                raise OSError("close failure")

        def connect(database, *args, **kwargs):
            kwargs["factory"] = CloseFailureConnection
            return real_connect(database, *args, **kwargs)

        with patch.object(sqlite_store.sqlite3, "connect", side_effect=connect), \
                patch.object(sqlite_store.SQLiteStore, "commit",
                             side_effect=LedgerError("INTEGRITY_FAILURE", "build failure")):
            self.assert_error("INTEGRITY_FAILURE", lambda: initialize(self.path))
        self.assertFalse(self.path.exists())
        self.assert_no_staging()

    def test_open_keeps_the_requested_path_bound_through_preflight_and_transactions(self):
        for parent in (False, True):
            for timing in ("preflight", "read", "write"):
                with self.subTest(parent=parent, timing=timing):
                    root = self.root / f"{parent}-{timing}"
                    left, right, alias = root / "old", root / "new", root / "current"
                    left.mkdir(parents=True)
                    right.mkdir()
                    for directory in (left, right):
                        initialize(directory / "db").close()
                    path = alias / "db" if parent else alias

                    def point_to(directory):
                        alias.unlink(missing_ok=True)
                        alias.symlink_to(directory if parent else directory / "db")

                    point_to(left)
                    if timing == "preflight":
                        run = subprocess.run

                        def move(*args, **kwargs):
                            result = run(*args, **kwargs)
                            point_to(right)
                            return result

                        with patch.object(subprocess, "run", side_effect=move):
                            self.assert_error("IO_ERROR", lambda: open_ledger(path).close())
                    else:
                        with open_ledger(path) as ledger:
                            point_to(right)
                            if timing == "read":
                                self.assert_error("IO_ERROR", ledger.verify)
                            else:
                                with self.assertRaises(LedgerError) as caught:
                                    ledger.execute(encode(create()))
                                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                                 ("IO_ERROR", "not_committed"))
                            point_to(left)
                            self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
                            self.assertFalse(ledger.execute(encode(create()))["replayed"])
                    with open_ledger(right / "db") as other:
                        self.assertEqual(other.verify()["counts"]["artifacts"], 0)
                    with open_ledger(left / "db") as original:
                        self.assertEqual(original.verify()["counts"]["artifacts"], int(timing != "preflight"))

    def test_initialization_links_the_built_database_not_a_replacement(self):
        link = os.link
        for keep in (True, False):
            with self.subTest(keep=keep):
                root = self.root / str(keep)
                root.mkdir()
                target, saved = root / "db", root / "saved"
                replaced = []

                def switch(src, dst, **options):
                    stage, = root.glob(".artifact-ledger-init-*/ledger.sqlite")
                    if keep:
                        stage.rename(saved)
                    else:
                        stage.unlink()
                    stage.write_bytes(b"other file")
                    replaced.append(stage)
                    return link(src, dst, **options)

                with patch.object(os, "link", side_effect=switch):
                    with self.assertRaises(LedgerError) as caught:
                        initialize(target).close()
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertEqual(replaced[0].read_bytes(), b"other file")
                self.assertEqual(target.exists(), keep)
                if keep:
                    self.assertTrue(target.samefile(saved))
                    with open_ledger(target) as ledger:
                        self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)

    def test_open_keeps_the_original_journal_directory_before_recovery(self):
        live, saved = self.root / "live", self.root / "saved"
        live.mkdir()
        path, journal = live / "db", live / "db-journal"
        initialize(path).close()
        db = sqlite3.connect(path, isolation_level=None)
        try:
            db.execute("PRAGMA cache_size=1")
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE pending(data BLOB)")
            db.execute("INSERT INTO pending VALUES(zeroblob(100000))")
            image, hot = path.read_bytes(), journal.read_bytes()
            self.assertEqual(hot[:8], bytes.fromhex("d9d505f920a163d7"))
        finally:
            db.close()
        path.write_bytes(image)
        run = subprocess.run

        def move_after_header(*args, **kwargs):
            result = run(*args, **kwargs)
            live.rename(saved)
            live.mkdir()
            os.link(saved / "db", path)
            journal.write_bytes(hot)
            return result

        with patch.object(subprocess, "run", side_effect=move_after_header):
            with self.assertRaises(LedgerError) as caught:
                open_ledger(path).close()
        self.assertEqual((caught.exception.code, caught.exception.commit_state),
                         ("IO_ERROR", "not_applicable"))
        self.assertTrue(path.samefile(saved / "db"))
        self.assertEqual(path.read_bytes(), image)
        self.assertEqual(journal.read_bytes(), hot)
        # Deliberately select the new location. Its own recovery must still work.
        (saved / "db").unlink()
        with open_ledger(path) as recovered:
            self.assertEqual(recovered.verify()["counts"]["artifacts"], 0)
        self.assertFalse(journal.exists())

    def test_same_name_and_main_file_do_not_authorize_a_new_journal_directory(self):
        for fresh in (False, True):
            with self.subTest(fresh=fresh):
                live, saved = self.root / str(fresh), self.root / ("old-" + str(fresh))
                live.mkdir()
                path = live / "db"
                if not fresh:
                    initialize(path).close()
                with (initialize if fresh else open_ledger)(path) as ledger:
                    live.rename(saved)
                    live.mkdir()
                    os.link(saved / "db", path)
                    self.assertTrue(path.samefile(saved / "db"))
                    trace = []
                    db = ledger._store.connection
                    db.set_trace_callback(trace.append)
                    try:
                        with self.assertRaises(LedgerError) as read:
                            ledger.verify()
                        with self.assertRaises(LedgerError) as write:
                            ledger.execute(encode(create()))
                    finally:
                        db.set_trace_callback(None)
                    self.assertEqual((read.exception.code, read.exception.commit_state),
                                     ("IO_ERROR", "not_applicable"))
                    self.assertEqual((write.exception.code, write.exception.commit_state),
                                     ("IO_ERROR", "not_committed"))
                    self.assertEqual(trace, [])
                    path.unlink()
                    live.rmdir()
                    saved.rename(live)
                    self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
                    self.assertFalse(ledger.execute(encode(create()))["replayed"])

    def test_directory_switch_at_transaction_end_retains_the_durable_outcome(self):
        for action in ("read", "write", "replay"):
            with self.subTest(action=action):
                root = self.root / action
                left, right, alias = root / "left", root / "right", root / "current"
                for directory in (left, right):
                    directory.mkdir(parents=True)
                    initialize(directory / "db").close()
                alias.symlink_to(left, target_is_directory=True)
                request = create()
                raw = encode(request)
                boundary = "COMMIT" if action == "write" else "ROLLBACK"
                seen = []

                def switch(sql):
                    if sql == boundary:
                        alias.unlink()
                        alias.symlink_to(right, target_is_directory=True)
                        seen.append(sql)

                with open_ledger(alias / "db") as ledger:
                    first = ledger.execute(raw) if action == "replay" else None
                    db = ledger._store.connection
                    db.set_trace_callback(switch)
                    try:
                        with self.assertRaises(LedgerError) as caught:
                            ledger.verify() if action == "read" else ledger.execute(raw)
                    finally:
                        db.set_trace_callback(None)
                    self.assertEqual(seen, [boundary])
                    self.assertFalse(db.in_transaction)
                    error = caught.exception
                    state = "not_applicable" if action == "read" else "committed"
                    self.assertEqual((error.code, error.commit_state), ("IO_ERROR", state))
                with open_ledger(right / "db") as replacement:
                    self.assertEqual(replacement.verify()["counts"]["artifacts"], 0)
                with open_ledger(left / "db") as original:
                    self.assertEqual(original.verify()["counts"]["artifacts"], int(action != "read"))
                    if action != "read":
                        keys = ("idempotency_scope_ref", "operation_kind", "idempotency_key")
                        lookup = original.get_operation(*(request[key] for key in keys))
                        record = lookup["idempotency_record"]
                        for key in (*keys, "result_ref", "recorded_at"):
                            self.assertEqual(error.details[key], record[key])
                        retried = original.execute(raw)
                        self.assertTrue(retried["replayed"])
                        self.assertEqual(retried["recorded_at"], record["recorded_at"])
                        if first is not None:
                            self.assertEqual(retried, dict(first, replayed=True))

    def test_same_main_file_does_not_allow_switching_the_journal_directory(self):
        for fresh in (True, False):
            with self.subTest(fresh=fresh):
                root = self.root / str(fresh)
                left, right, alias = root / "left", root / "right", root / "current"
                left.mkdir(parents=True)
                right.mkdir()
                alias.symlink_to(left, target_is_directory=True)
                if not fresh:
                    initialize(left / "db").close()
                with (initialize if fresh else open_ledger)(alias / "db") as ledger:
                    os.link(left / "db", right / "db")
                    alias.unlink()
                    alias.symlink_to(right, target_is_directory=True)
                    self.assertTrue((alias / "db").samefile(left / "db"))
                    with self.assertRaises(LedgerError) as caught:
                        ledger.verify()
                    self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                     ("IO_ERROR", "not_applicable"))
                    with self.assertRaises(LedgerError) as caught:
                        ledger.execute(encode(create()))
                    self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                     ("IO_ERROR", "not_committed"))
                    alias.unlink()
                    alias.symlink_to(left, target_is_directory=True)
                    self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)

    def test_directory_switch_during_transaction_preserves_commit_state(self):
        for action, state in (("read", "not_applicable"), ("write", "not_committed"), ("replay", "committed")):
            with self.subTest(action=action):
                root = self.root / action
                original, replacement, alias = root / "original", root / "replacement", root / "alias"
                for directory in (original, replacement):
                    directory.mkdir(parents=True)
                    initialize(directory / "db").close()
                alias.symlink_to(original, target_is_directory=True)
                with open_ledger(alias / "db") as ledger:
                    request = encode(create())
                    first = ledger.execute(request) if action == "replay" else None
                    db = ledger._store.connection
                    switched = []

                    def switch(sql):
                        if not switched and sql.startswith("INSERT" if action == "write" else "SELECT"):
                            alias.unlink()
                            alias.symlink_to(replacement, target_is_directory=True)
                            switched.append(sql)

                    db.set_trace_callback(switch)
                    try:
                        with self.assertRaises(LedgerError) as caught:
                            ledger.verify() if action == "read" else ledger.execute(request)
                    finally:
                        db.set_trace_callback(None)
                    self.assertEqual(len(switched), 1)
                    error = caught.exception
                    self.assertEqual((error.code, error.commit_state), ("IO_ERROR", state))
                    self.assertFalse(db.in_transaction)
                    alias.unlink()
                    alias.symlink_to(original, target_is_directory=True)
                    if first is not None:
                        self.assertEqual(error.details["result_ref"], first["result_ref"])
                        self.assertEqual(error.details["recorded_at"], first["recorded_at"])
                        self.assertEqual(ledger.execute(request), dict(first, replayed=True))
                    else:
                        self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
                        self.assertFalse(ledger.execute(request)["replayed"])
                with open_ledger(replacement / "db") as other:
                    self.assertEqual(other.verify()["counts"]["artifacts"], 0)

    def test_each_transaction_checks_new_sidecars_and_main_file_replacement(self):
        for write in (False, True):
            for suffix, code in (("-wal", "UNSUPPORTED_PROFILE"), ("-shm", "UNSUPPORTED_PROFILE"),
                                 ("-journal", "INTEGRITY_FAILURE"), ("", "IO_ERROR")):
                with self.subTest(write=write, suffix=suffix):
                    path = self.root / ("db-" + str(write) + suffix + ".sqlite")
                    saved = self.root / "original"
                    entry = Path(str(path) + suffix)
                    with initialize(path) as ledger:
                        before = path.read_bytes()
                        if not suffix:
                            path.rename(saved)
                            path.write_bytes(before)
                        elif suffix == "-journal":
                            entry.symlink_to("missing")
                        else:
                            entry.write_bytes(b"x" * 4096)
                        try:
                            with self.assertRaises(LedgerError) as caught:
                                if write:
                                    ledger.execute(encode(create()))
                                else:
                                    ledger.verify()
                            self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                             (code, "not_committed" if write else "not_applicable"))
                            self.assertEqual(path.read_bytes(), before)
                            if suffix == "-journal":
                                self.assertEqual(os.readlink(entry), "missing")
                            elif suffix:
                                self.assertEqual(entry.read_bytes(), b"x" * 4096)
                        finally:
                            if suffix:
                                entry.unlink(missing_ok=True)
                            else:
                                saved.replace(path)
                        self.assertFalse(ledger.execute(encode(create()))["replayed"])

    def test_header_failure_cannot_fall_back_to_sqlite(self):
        initialize(self.path).close()
        before = self.path.read_bytes()
        for failure in (OSError("spawn"), subprocess.TimeoutExpired("header", 5),
                        subprocess.CalledProcessError(1, "header"), None):
            with self.subTest(failure=failure):
                with patch.object(subprocess, "run", side_effect=failure,
                                  return_value=subprocess.CompletedProcess([], 0, b"{}")), \
                        patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                    self.assert_error("IO_ERROR", lambda: open_ledger(self.path).close())
                    connect.assert_not_called()
                self.assertEqual(self.path.read_bytes(), before)
        with open_ledger(self.path) as ledger:
            self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)

    def test_open_preserves_foreign_hot_journal_and_recovers_own(self):
        for own in (False, True):
            with self.subTest(own=own):
                path = self.root / ("own" if own else "foreign")
                if own:
                    initialize(path).close()
                else:
                    with sqlite3.connect(path) as db:
                        db.execute("CREATE TABLE ledger_format(profile TEXT)")
                        db.execute("INSERT INTO ledger_format VALUES ('foreign')")
                    db.close()
                stable = path.read_bytes()
                child = subprocess.run([sys.executable, "-IB", "-c", """
import os, signal, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA cache_size=1")
db.execute("BEGIN IMMEDIATE")
db.execute("UPDATE ledger_format SET profile=zeroblob(100000)")
os.kill(os.getpid(), signal.SIGKILL)
""", path], timeout=10)
                self.assertEqual(child.returncode, -signal.SIGKILL)
                journal = self.root / (path.name + "-journal")
                image, hot = path.read_bytes(), journal.read_bytes()
                self.assertNotEqual(image, stable)
                self.assertEqual(hot[:8], bytes.fromhex("d9d505f920a163d7"))
                if own:
                    with open_ledger(path) as ledger:
                        self.assertEqual(ledger.verify()["counts"]["artifacts"], 0)
                    self.assertEqual(path.read_bytes(), stable)
                    self.assertFalse(journal.exists())
                else:
                    self.assert_error("UNSUPPORTED_VERSION", lambda: open_ledger(path))
                    self.assertTrue(journal.exists(), "foreign hot journal was consumed")
                    self.assertEqual((path.read_bytes(), journal.read_bytes()), (image, hot))

    def test_open_rejects_wal_before_implicit_checkpoint(self):
        initialize(self.path).close()
        subprocess.run([sys.executable, "-IB", "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1], isolation_level=None)
db.execute("PRAGMA journal_mode=WAL")
db.execute("UPDATE ledger_format SET version=2")
os._exit(0)
""", self.path], check=True, timeout=10)
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        self.assertGreater(len(before[self.path.name + "-wal"]), 32)
        self.assert_error("UNSUPPORTED_PROFILE", lambda: open_ledger(self.path).close())
        self.assertEqual({p.name: p.read_bytes() for p in self.root.iterdir()}, before)

    def test_open_checks_sidecars_before_and_after_sqlite_connect(self):
        initialize(self.path).close()
        connect = sqlite3.connect
        for suffix, code in (("-wal", "UNSUPPORTED_PROFILE"), ("-shm", "UNSUPPORTED_PROFILE"),
                             ("-journal", "INTEGRITY_FAILURE")):
            for late in (False, True):
                with self.subTest(suffix=suffix, late=late):
                    sidecar = self.root / (self.path.name + suffix)
                    def attach(*args, **kwargs):
                        db = connect(*args, **kwargs)
                        if late:
                            sidecar.symlink_to("missing")
                        return db
                    if not late:
                        sidecar.symlink_to("missing")
                    try:
                        with patch.object(sqlite3, "connect", side_effect=attach) as opened:
                            self.assert_error(code, lambda: open_ledger(self.path).close())
                            self.assertEqual(opened.call_count, int(late))
                        self.assertEqual(os.readlink(sidecar), "missing")
                    finally:
                        sidecar.unlink(missing_ok=True)

    def test_write_rechecks_format_under_lock_before_inserting(self):
        with initialize(self.path) as ledger:
            db = sqlite3.connect(self.path, isolation_level=None)
            try:
                db.execute("CREATE TRIGGER skip BEFORE INSERT ON operations BEGIN SELECT RAISE(IGNORE); END")
                with self.assertRaises(LedgerError) as failure:
                    ledger.execute(encode(create()))
                self.assertEqual((failure.exception.code, failure.exception.commit_state),
                                 ("UNSUPPORTED_VERSION", "not_committed"))
                self.assertEqual(db.execute("SELECT COUNT(*) FROM records").fetchone(), (0,))
                db.execute("DROP TRIGGER skip")
            finally:
                db.close()
            first = ledger.execute(encode(create()))
            self.assertFalse(first["replayed"])
        with open_ledger(self.path) as ledger:
            self.assertEqual(ledger.execute(encode(create())), dict(first, replayed=True))

    def test_foreign_schema_objects_and_missing_constraints_are_rejected(self):
        mutations = {
            "trigger": ["CREATE TRIGGER omit_operations BEFORE INSERT ON operations BEGIN SELECT RAISE(IGNORE); END"],
            "view": ["CREATE VIEW artifact_view AS SELECT * FROM records"],
            "missing_index": ["DROP INDEX refs_target"],
            "missing_pk": ["DROP TABLE records",
                           "CREATE TABLE records (id TEXT, kind TEXT NOT NULL, data TEXT NOT NULL)",
                           "CREATE INDEX records_kind ON records(kind,id)"],
            "missing_fk": ["DROP TABLE payloads",
                           "CREATE TABLE payloads (blob_ref TEXT PRIMARY KEY, data BLOB NOT NULL)"],
            "missing_not_null": ["DROP TABLE payloads",
                                 "CREATE TABLE payloads (blob_ref TEXT PRIMARY KEY REFERENCES records(id), data BLOB)"],
        }
        for name, statements in mutations.items():
            with self.subTest(mutation=name):
                path = self.root / (name + ".sqlite")
                initialize(path).close()
                with sqlite3.connect(path) as connection:
                    for statement in statements:
                        connection.execute(statement)
                before = path.read_bytes()
                self.assert_error("UNSUPPORTED_VERSION", lambda: open_ledger(path))
                self.assertEqual(path.read_bytes(), before)

    def test_context_cleanup_preserves_committed_failure_and_identity(self):
        ledger = initialize(self.path)
        close = ledger._store.close
        try:
            with patch.object(ledger, "_success", side_effect=OSError("response preparation failure")), \
                    patch.object(ledger._store, "close", side_effect=OSError("close failure")):
                with self.assertRaises(LedgerError) as failure:
                    with ledger:
                        ledger.execute(encode(create()))
            error = failure.exception
            self.assertEqual((error.code, error.commit_state), ("IO_ERROR", "committed"))
            self.assertEqual(error.details["result_ref"], ARTIFACT)
            self.assertEqual(error.details["idempotency_scope_ref"], SCOPE)
            self.assertEqual(error.details["operation_kind"], "create_artifact")
            self.assertEqual(error.details["idempotency_key"], "create-quarterly")
            self.assertIn("recorded_at", error.details)
            self.assertTrue(error.__notes__)
        finally:
            close()
        with open_ledger(self.path) as reopened:
            self.assertEqual(reopened.verify()["counts"]["artifacts"], 1)

    def test_context_cleanup_preserves_callers_exception(self):
        ledger = initialize(self.path)
        close = ledger._store.close
        original = ValueError("caller failure")
        try:
            with patch.object(ledger._store, "close", side_effect=OSError("close failure")):
                with self.assertRaises(ValueError) as failure:
                    with ledger:
                        raise original
            self.assertIs(failure.exception, original)
            self.assertTrue(original.__notes__)
        finally:
            close()

    def test_context_without_prior_exception_still_reports_close_failure(self):
        ledger = initialize(self.path)
        close = ledger._store.close
        try:
            with patch.object(ledger._store, "close", side_effect=OSError("close failure")):
                def operation():
                    with ledger:
                        pass
                self.assert_error("IO_ERROR", operation)
        finally:
            close()


if __name__ == "__main__":
    unittest.main()
