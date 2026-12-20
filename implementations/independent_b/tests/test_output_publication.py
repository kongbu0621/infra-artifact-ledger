"""Exercise real CLI output files with bounded, local I/O fault injection."""
import errno
import os
import sqlite3
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize, open as open_ledger
from infra_artifact_ledger import cli, storage
from test_public_contract import append, create, import_request, wire


class OutputPublicationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.db = self.root/'ledger.sqlite'
        self.ledger = initialize(self.db)
        self.addCleanup(self.temp.cleanup)
        self.addCleanup(self.ledger.close)
        self.raw = b'x'*(1048576+17)
        self.ledger.execute(wire(create()))
        self.ledger.execute(wire(append(raw=self.raw)), payloads={'blob:one': self.raw})

    def output_args(self, directory, output):
        if output == 'blob':
            tokens = ['read-blob', '--db', self.db, '--blob-ref', 'blob:one', '--output', directory/'output']
        else:
            tokens = ['export', '--db', self.db, '--package', directory/'package', '--descriptor', directory/'descriptor']
        return cli.parser().parse_args(list(map(str, tokens)))

    def test_export_keeps_the_database_directory_through_open_and_final_reread(self):
        for phase in ('destinations', 'open', 'reread'):
            with self.subTest(phase=phase):
                root = self.root / phase
                live, saved = root / 'live', root / 'saved'
                live.mkdir(parents=True)
                db = live / 'db'
                initialize(db).close()
                before = db.read_bytes()
                package, descriptor = root / 'pkg', root / 'desc'
                args = ['export', '--db', str(db), '--package', str(package),
                        '--descriptor', str(descriptor)]
                if phase == 'destinations':
                    owner, name = cli.Output, '__init__'
                elif phase == 'open':
                    owner, name = cli, 'open_ledger'
                else:
                    owner, name = os, 'pread'
                original = getattr(owner, name)

                def move(*args, **kwargs):
                    if not saved.exists():
                        live.rename(saved)
                        live.mkdir()
                        os.link(saved / 'db', db)
                    return original(*args, **kwargs)

                with patch.object(owner, name, new=move):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertTrue(db.samefile(saved / 'db'))
                self.assertEqual(db.read_bytes(), before)
                for path in (package, descriptor):
                    self.assertEqual(path.exists(), phase == 'reread')

    def test_cli_checks_the_database_after_close_without_losing_committed_receipts(self):
        for action in ('init', 'verify', 'write', 'replay'):
            with self.subTest(action=action):
                root = self.root / action
                root.mkdir()
                db, saved, other = root / 'db', root / 'saved', root / 'other'
                initialize(other).close()
                before = other.read_bytes()
                request = create()
                raw = wire(request)
                if action != 'init':
                    with initialize(db) as initial:
                        if action == 'replay':
                            initial.execute(raw)
                command = 'write' if action == 'replay' else action
                args = [command, '--db', str(db)]
                if command == 'write':
                    (root / 'request').write_bytes(raw)
                    args += ['--request', str(root / 'request')]
                name = 'initialize' if command == 'init' else 'open_ledger'
                original = getattr(cli, name)

                def open_then_switch(*args, **kwargs):
                    ledger = original(*args, **kwargs)
                    close = ledger.close

                    def release():
                        close()
                        db.rename(saved)
                        other.rename(db)

                    ledger.close = release
                    return ledger

                with patch.object(cli, name, side_effect=open_then_switch):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(args))
                error = caught.exception
                state = 'committed' if command == 'write' else 'not_applicable'
                self.assertEqual((error.code, error.commit_state), ('IO_ERROR', state))
                self.assertEqual(db.read_bytes(), before)
                with open_ledger(saved) as ledger:
                    self.assertEqual(ledger.verify()['counts']['artifacts'], int(command == 'write'))
                    if command == 'write':
                        names = ('idempotency_scope_ref', 'operation_kind', 'idempotency_key')
                        lookup = ledger.get_operation(*(request[key] for key in names))
                        record = lookup['idempotency_record']
                        self.assertEqual(error.details, {key: record[key] for key in
                                                        (*names, 'result_ref', 'recorded_at')})
                        retried = ledger.execute(raw)
                        self.assertTrue(retried['replayed'])
                        self.assertEqual(retried['recorded_at'], record['recorded_at'])

    def test_changed_export_source_is_rejected_before_sqlite_recovers_another_database(self):
        for redirect in (True, False):
            with self.subTest(redirect=redirect):
                root = self.root / str(redirect)
                left, right, alias = root / 'left', root / 'right', root / 'current'
                for directory in (left, right):
                    directory.mkdir(parents=True)
                    initialize(directory / 'db').close()
                alias.symlink_to(left, target_is_directory=True)
                # Freeze a genuine hot journal with its corresponding uncommitted image.
                other = right / 'db'
                journal = right / 'db-journal'
                db = sqlite3.connect(other, isolation_level=None)
                try:
                    db.execute('PRAGMA cache_size=1')
                    db.execute('BEGIN IMMEDIATE')
                    db.execute('CREATE TABLE pending(data BLOB)')
                    db.execute('INSERT INTO pending VALUES(zeroblob(100000))')
                    image, hot = other.read_bytes(), journal.read_bytes()
                    self.assertEqual(hot[:8], bytes.fromhex('d9d505f920a163d7'))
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
                        left.rename(root / 'saved')
                        right.rename(left)
                    return original_open(*args, **kwargs)

                args = ['export', '--db', str(alias / 'db'), '--package', str(root / 'pkg'),
                        '--descriptor', str(root / 'desc')]
                with patch.object(cli, 'open_ledger', side_effect=switch):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertFalse((root / 'pkg').exists())
                self.assertFalse((root / 'desc').exists())
                self.assertTrue((alias / 'db-journal').exists(), 'replacement journal was consumed')
                self.assertEqual((alias / 'db-journal').read_bytes(), hot)
                self.assertEqual((alias / 'db').read_bytes(), image)
                # A deliberate open of that database must still perform normal recovery.
                with open_ledger(alias / 'db') as recovered:
                    self.assertEqual(recovered.verify()['counts']['artifacts'], 0)
                self.assertFalse((alias / 'db-journal').exists())

    def test_export_checks_database_selected_before_open(self):
        for suffix in ('-journal', '-wal', '-shm'):
            with self.subTest(suffix=suffix):
                root = self.root / suffix
                left, right, link = root / 'left', root / 'right', root / 'current'
                for directory in (left, right):
                    directory.mkdir(parents=True)
                    initialize(directory / 'db').close()
                link.symlink_to(left, target_is_directory=True)
                package, descriptor = root / 'pkg', right / ('db' + suffix)
                args = ['export', '--db', str(link / 'db'), '--package', str(package),
                        '--descriptor', str(descriptor)]

                original_open = cli.open_ledger

                def switch(path, **options):
                    link.unlink()
                    link.symlink_to(right, target_is_directory=True)
                    return original_open(path, **options)

                before = (right / 'db').read_bytes()
                with patch.object(cli, 'open_ledger', side_effect=switch):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertFalse(package.exists())
                self.assertFalse(descriptor.exists())
                self.assertEqual((right / 'db').read_bytes(), before)

    def test_export_checks_the_pair_after_the_last_read(self):
        db = self.root / 'source'
        initialize(db).close()
        pread = os.pread
        for action in ('replace', 'rewrite', 'current'):
            with self.subTest(action=action):
                package, descriptor = self.root / action, self.root / (action + '.json')
                args = ['export', '--db', str(db), '--package', str(package),
                        '--descriptor', str(descriptor)]
                seen = []

                def read_then_change(fd, count, offset):
                    data = pread(fd, count, offset)
                    current = package if os.path.samestat(os.fstat(fd), package.stat()) else descriptor
                    seen.append(current)
                    if len(seen) == 2:
                        changed = current if action == 'current' else seen[0]
                        original = changed.stat()
                        if action == 'replace':
                            changed.rename(self.root / 'saved')
                        changed.write_bytes(b'x' * original.st_size)
                        os.utime(changed, ns=(original.st_atime_ns, original.st_mtime_ns))
                    return data

                with patch.object(os, 'pread', side_effect=read_then_change):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertEqual(set(seen), {package, descriptor})
                changed = seen[-1] if action == 'current' else seen[0]
                self.assertEqual(changed.read_bytes(), b'x' * changed.stat().st_size)

    def test_link_uses_verified_output_even_if_stage_name_changes(self):
        target, saved = self.root / 'result', self.root / 'saved'
        link = os.link
        replaced = []

        def switch(src, dst, **options):
            stage, = self.root.glob('.ledger-b-output-*')
            stage.rename(saved)
            stage.write_bytes(b'other file')
            replaced.append(stage)
            return link(src, dst, **options)

        with patch.object(os, 'link', side_effect=switch):
            with self.assertRaises(LedgerError) as caught:
                storage.publish(target, b'verified')
        self.assertEqual(caught.exception.code, 'IO_ERROR')
        self.assertEqual(replaced[0].read_bytes(), b'other file')
        self.assertEqual(target.read_bytes(), b'verified')
        self.assertTrue(target.samefile(saved))

    def test_replaced_output_entries_never_report_success_or_delete_other_files(self):
        real_sync = os.fsync
        for phase in ('staged', 'published', 'cleanup', 'modified', 'same-size'):
            with self.subTest(phase=phase):
                directory = self.root / phase
                directory.mkdir()
                target, saved = directory / 'result', directory / 'saved'
                replaced = []

                def substitute(fd):
                    real_sync(fd)
                    if stat.S_ISDIR(os.fstat(fd).st_mode) != (phase != 'staged'):
                        return
                    entry = next(directory.glob('.*')) if phase in ('staged', 'cleanup') else target
                    if phase not in ('modified', 'same-size'):
                        entry.rename(saved)
                    if phase == 'same-size':
                        info = entry.stat()
                        entry.write_bytes(b'x' * info.st_size)
                        os.utime(entry, ns=(info.st_atime_ns, info.st_mtime_ns))
                    else:
                        entry.write_bytes(b'other file')
                    replaced.append(entry)

                with patch.object(os, 'fsync', side_effect=substitute):
                    with self.assertRaises(LedgerError) as caught:
                        storage.publish(target, b'expected bytes')
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertEqual(len(replaced), 1)
                expected = b'x' * len(b'expected bytes') if phase == 'same-size' else b'other file'
                self.assertEqual(replaced[0].read_bytes(), expected)
                if phase == 'staged':
                    self.assertFalse(target.exists())
                if phase == 'cleanup':
                    self.assertEqual(target.read_bytes(), b'expected bytes')
                if phase not in ('modified', 'same-size'):
                    self.assertEqual(saved.read_bytes(), b'expected bytes')

    def test_output_wrapper_failure_closes_owned_descriptor_once(self):
        for failure in (OSError('open'), KeyboardInterrupt('open')):
            with self.subTest(failure=failure):
                descriptors = []
                target = self.root / 'failed'

                def fail(fd, *args, **kwargs):
                    descriptors.append(fd)
                    raise failure

                with patch.object(os, 'fdopen', side_effect=fail):
                    expected = LedgerError if isinstance(failure, OSError) else KeyboardInterrupt
                    with self.assertRaises(expected) as caught:
                        storage.publish(target, b'expected bytes')
                if expected is LedgerError:
                    self.assertEqual(caught.exception.code, 'IO_ERROR')
                else:
                    self.assertIs(caught.exception, failure)
                self.assertEqual(len(descriptors), 1)
                try:
                    os.fstat(descriptors[0])
                except OSError as error:
                    self.assertEqual(error.errno, errno.EBADF)
                else:
                    os.close(descriptors[0])
                    self.fail('output file descriptor was left open')
                self.assertFalse(target.exists())
                self.assertFalse(list(self.root.glob('.ledger-b-output-*')))

    def test_export_rejects_directory_aliases_of_the_same_file_before_open(self):
        alias = self.root / 'alias'
        alias.symlink_to(self.root, target_is_directory=True)
        tokens = ['export', '--db', str(self.db), '--package', str(self.root / 'out'),
                  '--descriptor', str(alias / 'out')]
        with patch.object(cli, 'open_ledger', wraps=open_ledger) as opened:
            with self.assertRaises(LedgerError) as caught:
                cli.run(cli.parser().parse_args(tokens))
            self.assertEqual((caught.exception.code, caught.exception.commit_state),
                             ('INVALID_INPUT', 'not_applicable'))
            opened.assert_not_called()
        self.assertFalse((self.root / 'out').exists())

    def test_export_rechecks_both_files_after_ledger_close(self):
        db = self.root / 'source'
        initialize(db).close()
        package, descriptor = self.root / 'package', self.root / 'descriptor'
        args = ['export', '--db', str(db), '--package', str(package), '--descriptor', str(descriptor)]
        for target in (package, descriptor):
            with self.subTest(target=target.name):
                original_open = cli.open_ledger

                def opened(path, **options):
                    ledger = original_open(path, **options)
                    close = ledger.close

                    def replace_after_close():
                        close()
                        target.rename(self.root / ('saved-' + target.name))
                        target.write_bytes(b'other output')

                    ledger.close = replace_after_close
                    return ledger

                with patch.object(cli, 'open_ledger', side_effect=opened):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(args))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertEqual(target.read_bytes(), b'other output')
            package.unlink()
            descriptor.unlink()

    def test_export_does_not_follow_retargeted_output_or_accept_a_replaced_package(self):
        sync = os.fsync
        for phase in ('redirect', 'replace'):
            with self.subTest(phase=phase):
                destination = self.root / phase
                destination.mkdir()
                link = destination / 'to'
                link.symlink_to(destination, target_is_directory=True)
                package = destination / 'bundle'
                descriptor = link / (self.db.name + '-journal')
                tokens = ['export', '--db', str(self.db), '--package', str(package),
                          '--descriptor', str(descriptor)]
                synced = []

                def change(fd):
                    sync(fd)
                    if stat.S_ISDIR(os.fstat(fd).st_mode):
                        synced.append(fd)
                        if phase == 'redirect' and len(synced) == 1:
                            link.unlink()
                            link.symlink_to(self.root, target_is_directory=True)
                        if phase == 'replace' and len(synced) == 2:
                            package.rename(destination / 'saved')
                            package.write_bytes(b'other package')

                with patch.object(os, 'fsync', side_effect=change):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(cli.parser().parse_args(tokens))
                self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                 ('IO_ERROR', 'not_applicable'))
                self.assertFalse((self.root / (self.db.name + '-journal')).exists())
                if phase == 'redirect':
                    self.assertFalse((destination / descriptor.name).exists())
                else:
                    self.assertEqual(package.read_bytes(), b'other package')
                    self.assertTrue(descriptor.exists())
                with open_ledger(self.db) as ledger:
                    ledger.verify()

    def test_corrupt_staging_file_is_rejected_before_publication(self):
        before = self.db.read_bytes()
        original_operation = self.ledger.get_operation('demo:scope', 'append_version', 'append')
        original_bundle = self.ledger.export_bundle()
        real_fsync = os.fsync
        for output, stage in (('blob', 1), ('package', 1), ('descriptor', 2)):
            for damage in ('truncate', 'extend', 'change-byte'):
                with self.subTest(output=output, damage=damage):
                    directory = self.root/(output+'-'+damage)
                    directory.mkdir()
                    seen = 0
                    def damage_then_sync(fd):
                        nonlocal seen
                        info = os.fstat(fd)
                        if stat.S_ISREG(info.st_mode):
                            seen += 1
                            if seen == stage:
                                if damage == 'truncate':
                                    os.ftruncate(fd, info.st_size-1)
                                else:
                                    offset = info.st_size if damage == 'extend' else info.st_size//2
                                    os.pwrite(fd, b'!', offset)
                        return real_fsync(fd)
                    with patch.object(storage.os, 'fsync', side_effect=damage_then_sync):
                        with self.assertRaises(LedgerError) as caught:
                            cli.run(self.output_args(directory, output))
                    self.assertEqual((caught.exception.code, caught.exception.commit_state),
                                     ('INTEGRITY_FAILURE', 'not_applicable'))
                    self.assertEqual(seen, stage)
                    target = directory/('output' if output == 'blob' else output)
                    self.assertFalse(target.exists())
                    if output == 'descriptor':
                        self.assertEqual((directory/'package').read_bytes(), original_bundle['package_utf8'])
                    elif output == 'package':
                        self.assertFalse((directory/'descriptor').exists())
                    self.assertFalse(list(directory.glob('.ledger-b-output-*')))
                    self.assertEqual(self.db.read_bytes(), before)
                    self.assertEqual(self.ledger.get_operation('demo:scope', 'append_version', 'append'), original_operation)

    def test_output_io_failures_preserve_existing_result_and_allow_new_output(self):
        before = self.db.read_bytes()
        real_fdopen, real_fsync, real_link = os.fdopen, os.fsync, os.link
        for fault in ('read', 'file-sync', 'link', 'directory-sync'):
            with self.subTest(fault=fault):
                directory = self.root/fault
                directory.mkdir()
                class ReadFailure:
                    def __init__(self, stream): self.stream = stream
                    def __getattr__(self, name): return getattr(self.stream, name)
                    def __enter__(self): return self
                    def __exit__(self, *args): return self.stream.__exit__(*args)
                    def read(self, *args): raise OSError(errno.EIO, 'injected output read failure')
                def open_output(fd, mode='r', *args, **kwargs):
                    stream = real_fdopen(fd, mode, *args, **kwargs)
                    return ReadFailure(stream) if fault == 'read' and 'w' in mode else stream
                def sync_output(fd):
                    is_file = stat.S_ISREG(os.fstat(fd).st_mode)
                    if (fault == 'file-sync' and is_file) or (fault == 'directory-sync' and not is_file):
                        raise OSError(errno.EIO, 'injected output synchronization failure')
                    return real_fsync(fd)
                def link_output(*args, **kwargs):
                    if fault == 'link': raise OSError(errno.ENOSPC, 'injected publication failure')
                    return real_link(*args, **kwargs)
                with patch.object(storage.os, 'fdopen', side_effect=open_output), \
                     patch.object(storage.os, 'fsync', side_effect=sync_output), \
                     patch.object(storage.os, 'link', side_effect=link_output):
                    with self.assertRaises(LedgerError) as caught:
                        cli.run(self.output_args(directory, 'blob'))
                self.assertEqual((caught.exception.code, caught.exception.commit_state), ('IO_ERROR', 'not_applicable'))
                target = directory/'output'
                self.assertEqual(target.exists(), fault == 'directory-sync')
                if target.exists(): self.assertEqual(target.read_bytes(), self.raw)
                self.assertEqual(self.db.read_bytes(), before)
                self.assertFalse(list(directory.glob('.ledger-b-output-*')))
                retry = directory/'retry'
                retry.mkdir()
                self.assertEqual(cli.run(self.output_args(retry, 'blob'))['status'], 'OK')
                self.assertEqual((retry/'output').read_bytes(), self.raw)

    def test_complete_empty_and_chunk_boundary_outputs_remain_importable(self):
        for size in (0, 1048575, 1048576, 1048577):
            raw = (bytes(range(256))*4097)[:size]
            name = str(size)
            self.ledger.execute(wire(append('version:'+name, 'blob:'+name, 'root:'+name, raw, key=name)),
                                payloads={'blob:'+name: raw})
            args = cli.parser().parse_args(['read-blob', '--db', str(self.db), '--blob-ref', 'blob:'+name,
                                            '--output', str(self.root/name)])
            self.assertEqual(cli.run(args)['status'], 'OK')
            self.assertEqual((self.root/name).read_bytes(), raw)
        directory = self.root/'complete'
        directory.mkdir()
        self.assertEqual(cli.run(self.output_args(directory, 'package'))['status'], 'OK')
        with initialize(self.root/'imported.sqlite') as imported:
            imported.execute(wire(import_request()), package=(directory/'package').read_bytes(),
                             descriptor=(directory/'descriptor').read_bytes())
            self.assertEqual(imported.get_history('artifact:report'), self.ledger.get_history('artifact:report'))
            self.assertEqual(imported.read_blob('blob:one'), self.raw)
            self.assertEqual(imported.verify()['counts']['versions'], 5)


if __name__ == '__main__':
    unittest.main()
