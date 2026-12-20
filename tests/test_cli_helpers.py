"""Fault boundaries use real files and ledgers, without product fault flags."""

import errno
import os
import sqlite3
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger
from infra_artifact_ledger import cli
from acceptance_helpers import append, create, encode, SCOPE


class CLIFileBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def test_changed_export_source_is_rejected_before_sqlite_recovers_another_database(self):
        for redirect in (True, False):
            with self.subTest(redirect=redirect):
                root = self.root / str(redirect)
                left, right, alias = root / "left", root / "right", root / "current"
                for directory in (left, right):
                    directory.mkdir(parents=True)
                    initialize(directory / "db").close()
                alias.symlink_to(left, target_is_directory=True)
                # Freeze a genuine hot journal with its corresponding uncommitted image.
                other = right / "db"
                journal = right / "db-journal"
                db = sqlite3.connect(other, isolation_level=None)
                try:
                    db.execute("PRAGMA cache_size=1")
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("CREATE TABLE pending(data BLOB)")
                    db.execute("INSERT INTO pending VALUES(zeroblob(100000))")
                    image, hot = other.read_bytes(), journal.read_bytes()
                    self.assertEqual(hot[:8], bytes.fromhex("d9d505f920a163d7"))
                finally:
                    db.close()
                other.write_bytes(image)
                journal.write_bytes(hot)
                original_open = cli.open_ledger

                def switch(*args, **kwargs):
                    if redirect:
                        alias.unlink()
                        alias.symlink_to(right, target_is_directory=True)
                    else:
                        left.rename(root / "saved")
                        right.rename(left)
                    return original_open(*args, **kwargs)

                args = ["export", "--db", str(alias / "db"), "--package", str(root / "pkg"),
                        "--descriptor", str(root / "desc")]
                with patch.object(cli, "open_ledger", side_effect=switch):
                    with self.assertRaises(LedgerError) as caught:
                        cli._dispatch(cli._parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertFalse((root / "pkg").exists())
                self.assertFalse((root / "desc").exists())
                self.assertTrue((alias / "db-journal").exists(), "replacement journal was consumed")
                self.assertEqual((alias / "db-journal").read_bytes(), hot)
                self.assertEqual((alias / "db").read_bytes(), image)
                # A deliberate open of that database must still perform normal recovery.
                with open_ledger(alias / "db") as recovered:
                    self.assertEqual(recovered.verify()["counts"]["artifacts"], 0)
                self.assertFalse((alias / "db-journal").exists())

    def test_export_checks_database_selected_before_open(self):
        for suffix in ("-journal", "-wal", "-shm"):
            with self.subTest(suffix=suffix):
                root = self.root / suffix
                left, right, link = root / "left", root / "right", root / "current"
                for directory in (left, right):
                    directory.mkdir(parents=True)
                    initialize(directory / "db").close()
                link.symlink_to(left, target_is_directory=True)
                package, descriptor = root / "pkg", right / ("db" + suffix)
                args = ["export", "--db", str(link / "db"), "--package", str(package),
                        "--descriptor", str(descriptor)]

                original_open = cli.open_ledger

                def switch(path, **options):
                    link.unlink()
                    link.symlink_to(right, target_is_directory=True)
                    return original_open(path, **options)

                before = (right / "db").read_bytes()
                with patch.object(cli, "open_ledger", side_effect=switch):
                    with self.assertRaises(LedgerError) as caught:
                        cli._dispatch(cli._parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertFalse(package.exists())
                self.assertFalse(descriptor.exists())
                self.assertEqual((right / "db").read_bytes(), before)

    def test_export_checks_the_pair_after_the_last_read(self):
        db = self.root / "source"
        initialize(db).close()
        pread = os.pread
        for action in ("replace", "rewrite", "current"):
            with self.subTest(action=action):
                package, descriptor = self.root / action, self.root / (action + ".json")
                args = ["export", "--db", str(db), "--package", str(package),
                        "--descriptor", str(descriptor)]
                seen = []

                def read_then_change(fd, count, offset):
                    data = pread(fd, count, offset)
                    current = package if os.path.samestat(os.fstat(fd), package.stat()) else descriptor
                    seen.append(current)
                    if len(seen) == 2:
                        changed = current if action == "current" else seen[0]
                        original = changed.stat()
                        if action == "replace":
                            changed.rename(self.root / "saved")
                        changed.write_bytes(b"x" * original.st_size)
                        os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
                    return data

                with patch.object(os, "pread", side_effect=read_then_change):
                    with self.assertRaises(LedgerError) as caught:
                        cli._dispatch(cli._parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertEqual(set(seen), {package, descriptor})
                changed = seen[-1] if action == "current" else seen[0]
                self.assertEqual(changed.read_bytes(), b"x" * changed.stat().st_size)

    def test_link_uses_verified_output_even_if_stage_name_changes(self):
        target, saved = self.root / "result", self.root / "saved"
        link = os.link
        replaced = []

        def switch(src, dst, **options):
            stage, = self.root.glob(".artifact-ledger-*")
            stage.rename(saved)
            stage.write_bytes(b"other file")
            replaced.append(stage)
            return link(src, dst, **options)

        with patch.object(os, "link", side_effect=switch):
            with self.assertRaises(LedgerError) as caught:
                cli._publish(str(target), b"verified")
        self.assertEqual(caught.exception.code, "IO_ERROR")
        self.assertEqual(replaced[0].read_bytes(), b"other file")
        self.assertEqual(target.read_bytes(), b"verified")
        self.assertTrue(target.samefile(saved))

    def test_replaced_output_entries_never_report_success_or_delete_other_files(self):
        real_sync = os.fsync
        for phase in ("staged", "published", "cleanup", "modified", "same-size"):
            with self.subTest(phase=phase):
                directory = self.root / phase
                directory.mkdir()
                target, saved = directory / "result", directory / "saved"
                replaced = []

                def substitute(fd):
                    real_sync(fd)
                    if stat.S_ISDIR(os.fstat(fd).st_mode) != (phase != "staged"):
                        return
                    entry = next(directory.glob(".*")) if phase in ("staged", "cleanup") else target
                    if phase not in ("modified", "same-size"):
                        entry.rename(saved)
                    if phase == "same-size":
                        info = entry.stat()
                        entry.write_bytes(b"x" * info.st_size)
                        os.utime(entry, ns=(info.st_atime_ns, info.st_mtime_ns))
                    else:
                        entry.write_bytes(b"other file")
                    replaced.append(entry)

                with patch.object(os, "fsync", side_effect=substitute):
                    with self.assertRaises(LedgerError) as caught:
                        cli._publish(str(target), b"expected bytes")
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertEqual(len(replaced), 1)
                expected = b"x" * len(b"expected bytes") if phase == "same-size" else b"other file"
                self.assertEqual(replaced[0].read_bytes(), expected)
                if phase == "staged":
                    self.assertFalse(target.exists())
                if phase == "cleanup":
                    self.assertEqual(target.read_bytes(), b"expected bytes")
                if phase not in ("modified", "same-size"):
                    self.assertEqual(saved.read_bytes(), b"expected bytes")

    def test_output_wrapper_failure_closes_owned_descriptor_once(self):
        for failure in (OSError("open"), KeyboardInterrupt("open")):
            with self.subTest(failure=failure):
                descriptors = []
                target = self.root / "failed"

                def fail(fd, *args, **kwargs):
                    descriptors.append(fd)
                    raise failure

                with patch.object(os, "fdopen", side_effect=fail):
                    expected = LedgerError if isinstance(failure, OSError) else KeyboardInterrupt
                    with self.assertRaises(expected) as caught:
                        cli._publish(str(target), b"expected bytes")
                if expected is LedgerError:
                    self.assertEqual(caught.exception.code, "IO_ERROR")
                else:
                    self.assertIs(caught.exception, failure)
                self.assertEqual(len(descriptors), 1)
                try:
                    os.fstat(descriptors[0])
                except OSError as error:
                    self.assertEqual(error.errno, errno.EBADF)
                else:
                    os.close(descriptors[0])
                    self.fail("output file descriptor was left open")
                self.assertFalse(target.exists())
                self.assertFalse(list(self.root.glob(".artifact-ledger-*")))

    def test_export_rejects_directory_aliases_of_the_same_file_before_open(self):
        self.db = self.root / "db"
        initialize(self.db).close()
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        tokens = ["export", "--db", str(self.db), "--package", str(self.root / "out"),
                  "--descriptor", str(alias / "out")]
        with patch.object(cli, "open_ledger", wraps=open_ledger) as opened:
            with self.assertRaises(LedgerError) as caught:
                cli._dispatch(cli._parser().parse_args(tokens))
            self.assertEqual((caught.exception.code, caught.exception.commit_state),
                             ("INVALID_INPUT", "not_applicable"))
            opened.assert_not_called()
        self.assertFalse((self.root / "out").exists())

    def test_export_rechecks_both_files_after_ledger_close(self):
        db = self.root / "source"
        initialize(db).close()
        package, descriptor = self.root / "package", self.root / "descriptor"
        args = ["export", "--db", str(db), "--package", str(package), "--descriptor", str(descriptor)]
        for target in (package, descriptor):
            with self.subTest(target=target.name):
                original_open = cli.open_ledger

                def opened(path, **options):
                    ledger = original_open(path, **options)
                    close = ledger.close

                    def replace_after_close():
                        close()
                        target.rename(self.root / ("saved-" + target.name))
                        target.write_bytes(b"other output")

                    ledger.close = replace_after_close
                    return ledger

                with patch.object(cli, "open_ledger", side_effect=opened):
                    with self.assertRaises(LedgerError) as caught:
                        cli._dispatch(cli._parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertEqual(target.read_bytes(), b"other output")
            package.unlink()
            descriptor.unlink()

    def test_export_does_not_follow_retargeted_output_or_accept_a_replaced_package(self):
        self.db = self.root / "db"
        initialize(self.db).close()
        sync = os.fsync
        for phase in ("redirect", "replace"):
            with self.subTest(phase=phase):
                destination = self.root / phase
                destination.mkdir()
                link = destination / "to"
                link.symlink_to(destination, target_is_directory=True)
                package = destination / "bundle"
                descriptor = link / (self.db.name + "-journal")
                tokens = ["export", "--db", str(self.db), "--package", str(package),
                          "--descriptor", str(descriptor)]
                synced = []

                def change(fd):
                    sync(fd)
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        synced.append(fd)
                        if phase == "redirect" and len(synced) == 1:
                            link.unlink()
                            link.symlink_to(self.root, target_is_directory=True)
                        if phase == "replace" and len(synced) == 2:
                            package.rename(destination / "saved")
                            package.write_bytes(b"other package")

                with patch.object(os, "fsync", side_effect=change):
                    with self.assertRaises(LedgerError) as caught:
                        cli._dispatch(cli._parser().parse_args(tokens))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ("IO_ERROR", "not_applicable"))
                self.assertFalse((self.root / (self.db.name + "-journal")).exists())
                if phase == "redirect":
                    self.assertFalse((destination / descriptor.name).exists())
                else:
                    self.assertEqual(package.read_bytes(), b"other package")
                    self.assertTrue(descriptor.exists())
                with open_ledger(self.db) as ledger:
                    ledger.verify()

    def test_competing_destination_created_at_publish_is_preserved(self):
        destination = self.root / "result.bin"
        real_link = os.link

        def competing_link(source, target, **options):
            destination.write_bytes(b"other writer")
            return real_link(source, target, **options)

        with patch.object(cli.os, "link", side_effect=competing_link):
            with self.assertRaises(LedgerError) as caught:
                cli._publish(str(destination), b"requested output")
        self.assertEqual(caught.exception.code, "IO_ERROR")
        self.assertEqual(caught.exception.commit_state, "not_applicable")
        self.assertEqual(destination.read_bytes(), b"other writer")
        self.assertFalse(list(self.root.glob(".artifact-ledger-*")))

    def test_file_fsync_failure_has_no_published_output(self):
        destination = self.root / "result.bin"
        with patch.object(cli.os, "fsync", side_effect=OSError("synthetic fsync failure")):
            with self.assertRaises(LedgerError) as caught:
                cli._publish(str(destination), b"requested output")
        self.assertEqual(caught.exception.code, "IO_ERROR")
        self.assertFalse(destination.exists())
        self.assertFalse(list(self.root.glob(".artifact-ledger-*")))

    def test_directory_fsync_failure_keeps_already_published_output_and_reports_failure(self):
        destination = self.root / "result.bin"
        real_fsync = os.fsync
        calls = 0

        def fail_after_publish(descriptor):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise OSError("synthetic directory fsync failure")
            return real_fsync(descriptor)

        with patch.object(cli.os, "fsync", side_effect=fail_after_publish):
            with self.assertRaises(LedgerError) as caught:
                cli._publish(str(destination), b"requested output")
        self.assertEqual(caught.exception.code, "IO_ERROR")
        self.assertEqual(caught.exception.commit_state, "not_applicable")
        self.assertEqual(destination.read_bytes(), b"requested output")

    @unittest.skipUnless(hasattr(os, "mkfifo"), "Linux input-file boundary")
    def test_fifo_input_is_rejected_without_waiting_for_a_writer(self):
        source = self.root / "pipe"
        os.mkfifo(source)
        with self.assertRaises(LedgerError) as caught:
            cli._read_file(str(source), 1024, "request")
        self.assertEqual(caught.exception.code, "INVALID_INPUT")

    def test_payload_file_is_not_reopened_after_validated_snapshot(self):
        database = self.root / "ledger.sqlite"
        with initialize(database) as ledger:
            ledger.execute(encode(create()))
        request, payloads = append(payload=b"original bytes")
        request_path = self.root / "request.json"
        payload_path = self.root / "payload.bin"
        mapping_path = self.root / "payload-map.json"
        request_path.write_bytes(encode(request))
        payload_path.write_bytes(b"original bytes")
        mapping_path.write_bytes(encode([{"blob_ref": next(iter(payloads)), "input_path": str(payload_path)}]))
        original_payloads = cli._payloads

        def change_after_read(path):
            snapshot = original_payloads(path)
            payload_path.write_bytes(b"changed after validation")
            return snapshot

        args = cli._parser().parse_args(["write", "--db", str(database), "--request", str(request_path),
                                        "--payload-map", str(mapping_path)])
        with patch.object(cli, "_payloads", side_effect=change_after_read):
            cli._dispatch(args)
        with open_ledger(database) as ledger:
            self.assertEqual(ledger.read_blob("blob:quarterly-v1"), b"original bytes")
        self.assertEqual(payload_path.read_bytes(), b"changed after validation")

    def test_cleanup_error_preserves_confirmed_write_identity(self):
        database = self.root / "ledger.sqlite"
        initialize(database).close()
        request = create(key="cleanup\0key")
        request_path = self.root / "request.json"
        request_path.write_bytes(encode(request))
        args = cli._parser().parse_args(["write", "--db", str(database), "--request", str(request_path)])
        real_open = cli.open_ledger

        def failing_close_open(path):
            handle = real_open(path)
            real_close = handle.close

            def close():
                real_close()
                raise OSError("synthetic close failure")

            handle.close = close
            return handle

        with patch.object(cli, "open_ledger", side_effect=failing_close_open):
            with self.assertRaises(LedgerError) as caught:
                cli._dispatch(args)
        error = caught.exception
        self.assertEqual(error.code, "IO_ERROR")
        self.assertEqual(error.commit_state, "committed")
        self.assertEqual(error.details["idempotency_key"], request["idempotency_key"])
        with open_ledger(database) as ledger:
            stored = ledger.get_operation(SCOPE, "create_artifact", request["idempotency_key"])
            self.assertEqual(stored["idempotency_record"]["recorded_at"], error.details["recorded_at"])
            self.assertEqual(stored["result"]["artifact_id"], error.details["result_ref"])
            self.assertEqual(ledger.verify()["counts"]["idempotency_records"], 1)

    def test_oversized_error_keeps_exact_known_commit_identity(self):
        import json
        identity = {"result_ref": "artifact:report", "idempotency_scope_ref": "scope:report",
                    "operation_kind": "create_artifact", "idempotency_key": "key\0\n",
                    "recorded_at": "2026-09-20T00:00:00Z"}
        error = LedgerError("IO_ERROR", "x" * cli.MAX_JSON, "committed", dict(identity, noisy="y"))
        response = cli._encode_error(error)
        self.assertLessEqual(len(response), cli.MAX_JSON)
        parsed = json.loads(response)
        self.assertEqual(parsed["commit_state"], "committed")
        self.assertEqual(parsed["details"], identity)


if __name__ == "__main__":
    unittest.main()
