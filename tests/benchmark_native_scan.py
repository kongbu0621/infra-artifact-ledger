"""Alternate independently installed Ledger builds against one synthetic SQLite file."""
from hashlib import sha256
import json
import os
from pathlib import Path
from statistics import median
import subprocess
import sys
from tempfile import TemporaryDirectory

from infra_artifact_ledger import initialize
from acceptance_helpers import SCOPE, append, create, encode


READER = """
from hashlib import sha256
from pathlib import Path
import json,sys
from time import perf_counter_ns
from infra_artifact_ledger import open as ledger_open, sqlite_store

path = Path(sys.argv[1])
keys = json.load(sys.stdin)
root = Path(sqlite_store.__file__).resolve()
assert root.is_relative_to(Path(sys.prefix))
assert sha256(root.read_bytes()).hexdigest() == sys.argv[2]
start = perf_counter_ns()
with ledger_open(path) as handle:
    results = [handle.get_operation(*key) for key in keys]
elapsed = perf_counter_ns()-start
print(json.dumps([elapsed, results]))
"""


def run(base, candidate):
    builds = {
        'before': (base, '14826326a37451ff4c17757df395f0429eb05b32602bbbb71c6aac4537be7d4f'),
        'after': (candidate, 'e5c75b0a804d4879f42e46249294206f4bdd93cb6a195839d4286b88d43301e6'),
    }
    with TemporaryDirectory() as folder:
        db = Path(folder) / 'reports.sqlite'
        keys, expected = [], []
        with initialize(db) as writer:
            for i in range(128):
                artifact = f'artifact:report-{i}'
                for request, payloads in (
                        (create(artifact, key=f'create-{i}'), None),
                        append(str(i), artifact=artifact)):
                    writer.execute(encode(request), payloads=payloads)
                    key = (SCOPE, request['operation_kind'], request['idempotency_key'])
                    keys.append(key)
                    expected.append(writer.get_operation(*key))
        assert len(set(keys)) == len(keys) == 256
        baseline = sha256(db.read_bytes()).hexdigest()
        samples = {label: [] for label in builds}
        for i in range(6):
            for label in (builds if i % 2 == 0 else reversed(builds)):
                python, digest = builds[label]
                reader = subprocess.run([python, '-IB', '-c', READER, str(db), digest], cwd=folder,
                                        input=encode([list(key) for key in keys]), capture_output=True, timeout=60, check=True)
                assert not reader.stderr
                elapsed, actual = json.loads(reader.stdout)
                assert encode(actual) == encode(expected)
                assert sha256(db.read_bytes()).hexdigest() == baseline
                samples[label].append(elapsed)
        return dict(reads=len(keys), elapsed_ns=samples,
                    median_ms={k: round(median(v)/1e6, 2) for k,v in samples.items()})


if __name__ == '__main__':
    if not __debug__ or len(sys.argv) != 3:
        raise SystemExit('Expected original and candidate installation interpreters, assertions enabled')
    os.umask(0o077)
    print(json.dumps(run(*sys.argv[1:]), sort_keys=True))
