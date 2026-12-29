"""Exercise the retained projection on a real compact, growing ledger."""
from contextlib import closing
from hashlib import sha256
from importlib.metadata import version
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from acceptance_helpers import SCOPE, append, create, encode
from infra_artifact_ledger import LedgerError, initialize, open as open_ledger, service

OLD = '0.2.0a1+g424b6a0af0ea'
NEW = '0.2.0a1+g6677223b3753'


def read():
    path = Path('reports.sqlite')
    keys = json.loads(Path('queries.json').read_bytes())
    before = sha256(path.read_bytes()).digest()
    current = version('infra-artifact-ledger')
    assert Path(service.__file__).resolve().is_relative_to(Path(sys.prefix))
    with patch.object(service, 'validate_metadata', wraps=service.validate_metadata) as validate:
        start = perf_counter_ns()
        with open_ledger(path) as reader:
            answers = [reader.get_operation(*key) for key in keys]
        elapsed = perf_counter_ns()-start
    assert sha256(path.read_bytes()).digest() == before
    return dict(version=current, validations=validate.call_count, elapsed_ns=elapsed,
                response=sha256(encode(answers)).hexdigest())


def run(old, new):
    assert version('infra-artifact-ledger') == NEW
    assert Path(service.__file__).resolve().is_relative_to(Path(sys.prefix))
    with TemporaryDirectory() as temp:
        path = Path(temp)/'reports.sqlite'
        keys = []
        with initialize(path) as writer:
            for i in range(520):
                artifact = f'artifact:report-{i}'
                key = f'{i:04}-' + 'k'*175
                for request, payloads in ((create(artifact, key=key), None),
                                          append(str(i), artifact=artifact, key=key)):
                    writer.execute(encode(request), payloads=payloads)
                    if i in (0, 1, 15, 64, 100, 159, 250, 299, 321, 400, 511, 519):
                        keys.append((SCOPE, request['operation_kind'], key))
        (path.parent/'queries.json').write_bytes(encode(keys))
        with open_ledger(path) as reader:
            expected = sha256(encode([reader.get_operation(*key) for key in keys])).hexdigest()
            sample = reader._operation_rows
            assert len(sample) == 3120
            chars = sum(len(s) for row in sample for s in row)
            assert 1024**2 < chars <= 3*1024**2
        rows = []
        for python, identity in ((old, OLD), (new, NEW), (new, NEW), (old, OLD)):
            raw = subprocess.check_output([python, '-IB', str(Path(__file__).resolve()), '--read'],
                                          cwd=temp, timeout=120)
            result = json.loads(raw)
            assert result.pop('response') == expected
            assert result['version'] == identity
            assert result['validations'] == (len(keys) if identity == OLD else 1)
            rows.append(result)
        with open_ledger(path) as reader:
            reader.get_operation(*keys[0])
            assert reader._operation_rows
            with closing(sqlite3.connect(path, timeout=0)) as db:
                db.execute('BEGIN EXCLUSIVE')
                db.execute("UPDATE operations SET data='{}' WHERE scope=? AND kind=? AND key=?", keys[-1])
                assert db.total_changes == 1
                db.commit()
            try:
                reader.get_operation(*keys[0])
            except LedgerError as error:
                assert error.code == 'INTEGRITY_FAILURE' and reader._operation_rows is None
            else:
                raise AssertionError('missed changed receipt')
        return dict(characters=chars, rows=len(sample), queries=len(keys), trials=rows)


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Requires assertions')
    print(json.dumps(read() if sys.argv[1:] == ['--read'] else run(*sys.argv[1:]), sort_keys=True))
