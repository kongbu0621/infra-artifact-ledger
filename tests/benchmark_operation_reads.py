"""Repeat public receipt reads on a synthetic ledger, with full response checks."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter_ns

from infra_artifact_ledger import initialize, open as open_ledger
from acceptance_helpers import SCOPE, append, create, encode


def run():
    with TemporaryDirectory() as root:
        path = Path(root) / 'reports.sqlite'
        expected = {}
        with initialize(path) as writer:
            for i in range(128):
                artifact = f'artifact:report-{i}'
                for request, payloads in (
                    (create(artifact, key=f'create-{i}'), None),
                    append(str(i), artifact=artifact),
                ):
                    writer.execute(encode(request), payloads=payloads)
                    key = (SCOPE, request['operation_kind'], request['idempotency_key'])
                    response = writer.get_operation(*key)
                    if response['idempotency_record']['idempotency_key'] != key[-1]:
                        raise RuntimeError('incorrect receipt')
                    expected[key] = response
        if len(expected) != 256:
            raise RuntimeError('missing seed operation')
        before = sha256(path.read_bytes()).digest()
        samples = []
        for _ in range(3):
            start = perf_counter_ns()
            with open_ledger(path) as reader:
                actual = {key: reader.get_operation(*key) for key in expected}
            elapsed = perf_counter_ns() - start
            if encode(list(actual.values())) != encode(list(expected.values())):
                raise RuntimeError('response mismatch')
            if sha256(path.read_bytes()).digest() != before:
                raise RuntimeError('database bytes changed')
            samples.append(elapsed)
        return dict(reads=len(expected), elapsed_ns=samples)


if __name__ == '__main__':
    print(json.dumps(run()))
