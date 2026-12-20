"""Independent B A1 operations over a private object-row SQLite format."""
from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps
import sqlite3

from . import contract as c
from . import storage, transport


def _read(method):
    @wraps(method)
    def call(self, *args, **kwargs):
        try:
            with self._view():
                return method(self, *args, **kwargs)
        except c.LedgerError as exc:
            exc.commit_state = 'not_applicable'
            raise
        except sqlite3.Error as exc:
            raise c.LedgerError(storage.read_error_code(exc), 'database read failed') from exc
        except (OSError, ValueError) as exc:
            raise c.LedgerError('IO_ERROR', 'read failed') from exc
    return call


def _busy(exc):
    return (getattr(exc, 'sqlite_errorcode', 0) & 255) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def _now():
    return datetime.now(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _response(op, replayed):
    return dict(status='COMMITTED', commit_state='committed',
                operation_kind=op['operation_kind'], result_ref=op['result_ref'],
                recorded_at=op['recorded_at'], replayed=replayed)


def _identity_details(op):
    return {key: op[key] for key in ('result_ref', 'idempotency_scope_ref',
            'operation_kind', 'idempotency_key', 'recorded_at')}


class Ledger:
    def __init__(self, connection, binding):
        self._db = connection
        self._binding = binding

    def close(self):
        try:
            self._db.close()
        except sqlite3.Error as exc:
            raise c.LedgerError('IO_ERROR', 'database close failed') from exc

    def __enter__(self):
        return self

    def __exit__(self, kind, value, traceback):
        try:
            self.close()
        except BaseException:
            # Preserve the operation's error, especially committed/unknown
            # outcomes. A standalone close failure must still reach the caller.
            if kind is None:
                raise
            BaseException.add_note(value, 'Ledger connection cleanup also failed.')

    def _check_location(self):
        # This also works after the CLI releases the SQLite connection.
        try:
            self._binding.check()
        except OSError as exc:
            raise c.LedgerError('IO_ERROR', 'database location unavailable') from exc

    def _end_view(self, *, read_failed=False):
        try:
            self._db.execute('ROLLBACK')
        except (sqlite3.Error, OSError, KeyboardInterrupt, SystemExit) as error:
            if isinstance(error, sqlite3.Error):
                code = getattr(error, 'sqlite_errorcode', 0) & 255
                if code not in (sqlite3.SQLITE_INTERRUPT, sqlite3.SQLITE_ABORT, sqlite3.SQLITE_AUTH):
                    raise  # Do not retry a storage failure.
            # The interruption can precede SQLite's call (e.g. Ctrl-C), or
            # follow a completed rollback. Retry only an outstanding release,
            # never the query. _view owns this transaction.
            try:
                if self._db.in_transaction:
                    self._db.execute('ROLLBACK')
            except BaseException:
                BaseException.add_note(error, 'Read lock release failed; close the handle.')
            else:
                if read_failed:
                    return  # The primary read error survives.
            raise

    @contextmanager
    def _view(self):
        # BEGIN can take effect before an exception reaches the caller. Include
        # that attempt in cleanup, but never roll back a preexisting transaction.
        self._binding.check(sidecars=True)
        started = not self._db.in_transaction
        try:
            self._db.execute('BEGIN')
            started = True
            storage.validate_format(self._db)
            yield
            self._check_location()
        except BaseException as error:
            try:
                if started:
                    self._end_view(read_failed=True)
            except BaseException:
                BaseException.add_note(error, 'Read cleanup also failed; close the handle before continuing.')
            raise
        else:
            self._end_view()
            self._check_location()

    def _objects(self):
        objects = {}
        for identity, kind, document in self._db.execute('SELECT owned_id, kind, document FROM b_objects'):
            try:
                value = c.parse(document)
                c.record(kind, value)
                c.require(value[c.KINDS[kind][1]] == identity, 'stored identity mismatch', 'INTEGRITY_FAILURE')
                objects[identity] = (kind, value)
            except c.LedgerError as exc:
                # The index itself may be corrupt. Never copy an unvalidated
                # database key into a public error or verification report.
                raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored object') from exc
        return objects

    def _operation_rows(self):
        for scope, kind, key, document in self._db.execute('SELECT scope, kind, request_key, document FROM b_operations'):
            try:
                value = c.parse(document)
                c.operation(value)
                triple = c.operation_identity(value)
                c.require(triple == (scope, kind, key), 'stored operation identity', 'INTEGRITY_FAILURE')
            except c.LedgerError as exc:
                raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored operation') from exc
            yield triple, value

    def _operations(self):
        return dict(self._operation_rows())

    def _record(self, kind, identity):
        c.require(type(kind) is str and kind in c.KINDS, 'record kind')
        c.stable(identity)
        row = self._db.execute('SELECT kind, document FROM b_objects WHERE owned_id=?', (identity,)).fetchone()
        c.require(row is not None and row[0] == kind, 'record not found', 'NOT_FOUND')
        try:
            result = c.parse(row[1])
            c.record(kind, result)
            c.require(result[c.KINDS[kind][1]] == identity, 'stored object identity', 'INTEGRITY_FAILURE')
            return result
        except c.LedgerError as exc:
            raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored record') from exc

    def _blob(self, identity):
        record = self._record('blob', identity)
        size, data_type = self._db.execute('SELECT length(content), typeof(content) FROM b_objects WHERE owned_id=?', (identity,)).fetchone()
        c.require(data_type == 'blob' and size == record['byte_length'],
                  'stored payload type or length', 'INTEGRITY_FAILURE')
        raw = self._db.execute('SELECT content FROM b_objects WHERE owned_id=?', (identity,)).fetchone()[0]
        c.check_bytes(record, raw)
        return raw

    @_read
    def get_record(self, kind, id):
        return c.success_data(self._record(kind, id))

    def _checked_metadata(self):
        # A successful operation must resolve to an intact metadata graph.
        # Payload damage is checked separately and cannot erase a receipt.
        objects, operations = self._objects(), self._operations()
        try:
            c.graph(objects, operations)
        except c.LedgerError as exc:
            # Limits on an incoming package are input errors. An impossible
            # closure already in this database is damaged metadata.
            if exc.code != 'RESOURCE_LIMIT':
                raise
            raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored content size') from exc
        return objects, operations

    @_read
    def get_history(self, artifact_id):
        c.stable(artifact_id)
        objects, _ = self._checked_metadata()
        artifact = objects.get(artifact_id)
        c.require(artifact is not None and artifact[0] == 'artifact', 'record not found', 'NOT_FOUND')
        return c.success_data(_history(objects, artifact_id, artifact[1]))

    def _operation(self, triple):
        row = self._db.execute('SELECT document FROM b_operations WHERE scope=? AND kind=? AND request_key=?', triple).fetchone()
        if row is None:
            return None
        try:
            op = c.parse(row[0])
            c.operation(op)
            c.require(c.operation_identity(op) == triple, 'stored operation identity', 'INTEGRITY_FAILURE')
            return op
        except c.LedgerError as exc:
            raise c.LedgerError('INTEGRITY_FAILURE', 'invalid stored operation') from exc

    @_read
    def get_operation(self, scope, kind, key):
        query = dict(idempotency_scope_ref=scope, operation_kind=kind, idempotency_key=key)
        triple = c.operation_identity(query)
        op = self._operation(triple)
        if op is None:
            # A missing index entry is not proof that the receipt is absent.
            for stored, _ in self._operation_rows():
                c.require(stored != triple, 'operation lookup missed a receipt', 'INTEGRITY_FAILURE')
            raise c.LedgerError('NOT_FOUND', 'operation not found')
        objects, _ = self._checked_metadata()
        return c.success_data(dict(idempotency_record=op, result=objects[op['result_ref']][1]))

    @_read
    def read_blob(self, blob_ref):
        return self._blob(blob_ref)

    def _check_content_coverage(self):
        # An empty BLOB is present. Only a SQL NULL means no payload. Check
        # ownership without loading unrelated or potentially oversized bytes.
        mismatch = self._db.execute(
            "SELECT 1 FROM b_objects WHERE (kind='blob') != (content IS NOT NULL) LIMIT 1"
        ).fetchone()
        c.require(mismatch is None, 'payload coverage differs from Blob records', 'INTEGRITY_FAILURE')

    def _verify(self):
        failures = []
        count = 0
        def note(location, reason):
            nonlocal count
            count += 1
            if len(failures) < 100:
                failures.append(dict(location=location, reason=reason))
        objects, operations = {}, {}
        try:
            objects = self._objects()
            operations = self._operations()
            c.graph(objects, operations)
        except c.LedgerError as exc:
            note('metadata', exc.message)
        try:
            self._check_content_coverage()
        except c.LedgerError as exc:
            note('payloads', exc.message)
        # Always visit every stored blob, including after the report fills up.
        verified_count = verified_bytes = 0
        # Decode each index inside the reporting boundary. An invalid TEXT
        # value must not abort cursor iteration and hide the next bad Blob.
        for kind, key in self._db.execute(
                "SELECT typeof(owned_id), substr(CAST(owned_id AS BLOB),1,257) "
                "FROM b_objects WHERE kind='blob'"):
            try:
                # A StableId can contain at most 256 ASCII bytes. Retain an
                # extra byte to reject a long key rather than accept its prefix.
                c.require(kind == 'text', 'invalid blob ID type', 'INTEGRITY_FAILURE')
                identity = storage.decode_text(key)
                c.stable(identity)
            except c.LedgerError as exc:
                note('blob', exc.message)
                continue
            try:
                raw = self._blob(identity)
                verified_count += 1
                verified_bytes += len(raw)
                c.bounded(verified_bytes, c.SAFE_INT, 'verified bytes')
            except c.LedgerError as exc:
                note(identity, exc.message)
        if failures:
            raise c.LedgerError('INTEGRITY_FAILURE', 'ledger verification failed',
                               details=dict(failures=failures, truncated=count > 100))
        counts = {collection: sum(kind == expected for kind, _ in objects.values())
                  for expected, (collection, _) in c.KINDS.items()}
        counts['idempotency_records'] = len(operations)
        return dict(counts=counts, verified_blob_count=verified_count, verified_byte_length=verified_bytes)

    @_read
    def verify(self):
        return c.success_data(self._verify())

    @_read
    def export_bundle(self):
        self._verify()
        objects, operations = self._objects(), self._operations()
        meta = c.empty_metadata()
        for identity in sorted(objects):
            kind, value = objects[identity]
            meta[c.KINDS[kind][0]].append(value)
        meta['idempotency_records'] = [operations[key] for key in sorted(operations)]
        return transport.pack(meta, self._blob)

    def execute(self, request_utf8, *, payloads=None, package=None, descriptor=None):
        started = attempted_commit = committed = False
        original = None
        replaying = False
        try:
            request = c.parse(request_utf8)
            c.fields(request, ('profile', 'contract_version', 'operation_kind',
                               'idempotency_scope_ref', 'idempotency_key', 'body'), {'request_fingerprint'})
            c.require(request['profile'] == c.PROFILE, 'profile', 'UNSUPPORTED_PROFILE')
            c.require(request['contract_version'] == c.VERSION, 'contract version', 'UNSUPPORTED_VERSION')
            triple = c.operation_identity(request)
            kind = request['operation_kind']
            body = request['body']
            incoming, incoming_ops, frozen = {}, {}, {}
            if kind == 'create_artifact':
                c.require(payloads is None and package is None and descriptor is None, 'create arguments')
                c.fields(body, ('artifact',))
                c.record('artifact', body['artifact'], new=True)
            elif kind == 'append_version':
                c.require(isinstance(payloads, Mapping) and package is None and descriptor is None, 'append arguments')
                c.fields(body, ('version', 'content_roots', 'blobs', 'manifests', 'provenance_links'))
                c.record('version', body['version'], new=True)
                total = 0
                for identity, raw in payloads.items():
                    c.stable(identity)
                    c.require(type(raw) is bytes and identity not in frozen, 'immutable payload bytes')
                    c.bounded(len(raw), c.BLOB, 'blob bytes')
                    total += len(raw)
                    c.bounded(total, c.PAYLOAD, 'input payload bytes')
                    frozen[identity] = raw
                for object_kind in ('content_root', 'blob', 'manifest', 'provenance_link'):
                    collection, id_key = c.KINDS[object_kind]
                    c.require(type(body[collection]) is list, collection)
                    for item in body[collection]:
                        c.record(object_kind, item, new=object_kind == 'provenance_link')
                        c.require(item[id_key] not in incoming and item[id_key] != body['version']['version_id'],
                                  'duplicate append ID', 'IDENTITY_CONFLICT')
                        if object_kind == 'provenance_link':
                            c.require(item['subject_version_ref'] == body['version']['version_id'],
                                      'provenance subject', 'INTEGRITY_FAILURE')
                        incoming[item[id_key]] = (object_kind, item)
                for identity, raw in frozen.items():
                    if identity in incoming:
                        c.require(incoming[identity][0] == 'blob', 'payload identity type')
                        c.check_bytes(incoming[identity][1], raw)
            else:
                c.require(payloads is None and package is not None and descriptor is not None, 'import arguments')
                c.fields(body, ('import_receipt_id',))
                c.stable(body['import_receipt_id'])
                meta, incoming, incoming_ops, frozen = transport.unpack(package, descriptor)
                body = dict(import_receipt_id=body['import_receipt_id'], bundle=meta)
            fingerprint = c.digest(c.encode(dict(contract_version=c.VERSION,
                idempotency_scope_ref=request['idempotency_scope_ref'], operation_kind=kind, body=body)))
            if 'request_fingerprint' in request:
                c.digest_shape(request['request_fingerprint'])
                c.require(request['request_fingerprint'] == fingerprint, 'request fingerprint', 'INVALID_INPUT')
            # Include BEGIN acknowledgement failures in cleanup, without
            # claiming a transaction already active on this handle. Reading
            # the state first also rejects a closed handle before any attempt.
            self._binding.check(sidecars=True)
            started = not self._db.in_transaction
            self._db.execute('BEGIN IMMEDIATE')
            started = True
            # Validate the actual persistent schema while holding the writer lock.
            storage.validate_format(self._db)
            original = self._operation(triple)
            if original is not None:
                c.require(original['request_fingerprint'] == fingerprint,
                          'key bound to another request', 'IDEMPOTENCY_CONFLICT')
                # Establish the known commit before checking retained metadata.
                # Damage to other records cannot turn it into an uncommitted write.
                replaying = True
            objects, operations = self._checked_metadata()
            self._check_content_coverage()
            if replaying:
                _check_replay_records(original, body, incoming, incoming_ops, objects, operations)
                # A successful receipt replays before complete-history comparison:
                # the destination may legitimately have appended since import.
                if kind == 'append_version':
                    _, blob_ids = c.closure(objects, body['version']['content_root_ref'])
                elif kind == 'import_bundle':
                    blob_ids = set(frozen)
                else:
                    blob_ids = set()
                try:
                    c.require(frozen.keys() <= blob_ids, 'extra payload')
                    for identity in blob_ids:
                        if identity in frozen:
                            c.check_bytes(objects[identity][1], frozen[identity])
                except c.LedgerError:
                    # Reject bad retransmissions without claiming a successful
                    # replay. Retained-metadata/content failures keep the commit.
                    replaying = False
                    raise
                for identity in blob_ids:
                    self._blob(identity)
                self._check_location()
                self._db.execute('ROLLBACK')
                started = False
                self._check_location()
                return _response(original, True)
            original = None
            now = _now()
            additions, history_ops = {}, {}
            if kind == 'create_artifact':
                item = {**body['artifact'], 'recorded_at': now}
                result_id = item['artifact_id']
                c.require(result_id not in objects, 'artifact ID exists', 'IDENTITY_CONFLICT')
                additions[result_id] = ('artifact', item)
            elif kind == 'append_version':
                item = {**body['version'], 'recorded_at': now}
                result_id = item['version_id']
                c.require(result_id not in objects, 'version ID exists', 'IDENTITY_CONFLICT')
                c.require(item['artifact_id'] in objects and objects[item['artifact_id']][0] == 'artifact',
                          'artifact not found', 'NOT_FOUND')
                additions[result_id] = ('version', item)
                for identity, (object_kind, value) in incoming.items():
                    if object_kind == 'provenance_link':
                        c.require(identity not in objects, 'provenance ID exists', 'IDENTITY_CONFLICT')
                        value = {**value, 'recorded_at': now}
                    self._converge(objects, identity, object_kind, value)
                    additions[identity] = (object_kind, value)
                combined = {**objects, **additions}
                used, blob_ids = c.closure(combined, item['content_root_ref'])
                c.require(all(identity in used for identity, (k, _) in incoming.items()
                              if k != 'provenance_link'), 'unrelated content')
                c.require(frozen.keys() <= blob_ids, 'extra payload')
                c.bounded(sum(combined[identity][1]['byte_length'] for identity in blob_ids),
                          c.PAYLOAD, 'version closure bytes')
                c.require(all(identity in objects or identity in frozen for identity in blob_ids),
                          'new blob bytes missing')
                for identity, raw in frozen.items():
                    c.check_bytes(combined[identity][1], raw)
                for identity in blob_ids:
                    if identity in objects:
                        self._blob(identity)
            else:
                result_id = body['import_receipt_id']
                c.require(result_id not in objects and result_id not in incoming,
                          'receipt ID exists', 'IDENTITY_CONFLICT')
                c.require(triple not in incoming_ops, 'import claims historical key', 'IDEMPOTENCY_CONFLICT')
                for identity, (object_kind, item) in incoming.items():
                    self._converge(objects, identity, object_kind, item)
                    if object_kind == 'artifact' and identity in objects:
                        c.require(_history(objects, identity, item) == _history(incoming, identity, item),
                                  'complete artifact history differs', 'IDENTITY_CONFLICT')
                    if object_kind == 'blob' and identity in objects:
                        self._blob(identity)
                for key, value in incoming_ops.items():
                    c.require(key not in operations or operations[key] == value,
                              'historical operation differs', 'IDEMPOTENCY_CONFLICT')
                additions.update(incoming)
                history_ops.update(incoming_ops)
                receipt = dict(import_receipt_id=result_id, recorded_at=now,
                               imported_artifact_refs=sorted(identity for identity, (k, _) in incoming.items() if k == 'artifact'))
                additions[result_id] = ('import_receipt', receipt)
            op = {name: request[name] for name in ('idempotency_scope_ref', 'operation_kind', 'idempotency_key')}
            op.update(request_fingerprint=fingerprint, result_ref=result_id, recorded_at=now)
            c.graph({**objects, **additions}, {**operations, **history_ops, triple: op})
            for identity, (object_kind, item) in additions.items():
                if identity not in objects:
                    self._db.execute('INSERT INTO b_objects VALUES (?,?,?,?)',
                        (identity, object_kind, c.encode(item), frozen.get(identity) if object_kind == 'blob' else None))
            for key, item in {**history_ops, triple: op}.items():
                if key not in operations:
                    self._db.execute('INSERT INTO b_operations VALUES (?,?,?,?)', (*key, c.encode(item)))
            response = _response(op, False)
            self._check_location()
            attempted_commit = True
            self._db.execute('COMMIT')
            committed = True
            started = False
            # A path change during COMMIT cannot undo a confirmed write.
            self._check_location()
            return response
        except BaseException as exc:
            if not isinstance(exc, Exception):
                # Preserve the original interruption, including lost COMMIT
                # acknowledgement. Cleanup does not determine durable outcome.
                try:
                    if started and self._db.in_transaction:
                        self._db.execute('ROLLBACK')
                except BaseException:
                    BaseException.add_note(exc, 'Transaction cleanup also failed; close and query the original identity before retrying.')
                raise
            state = 'not_committed'
            details = None
            if committed or replaying:
                state, details = 'committed', _identity_details(original if replaying else op)
                try:
                    if started and self._db.in_transaction:
                        self._db.execute('ROLLBACK')
                except BaseException:
                    # Cleanup cannot make an already confirmed commit unknown.
                    BaseException.add_note(exc, 'Committed transaction cleanup also failed; close the handle before continuing.')
            elif started:
                try:
                    active = self._db.in_transaction
                    if not active and attempted_commit:
                        raise RuntimeError('transaction outcome unavailable')
                    # SQLite may have already rolled back a failed statement.
                    # Before COMMIT was attempted, inactivity is not an
                    # ambiguous commit; an active transaction still needs rollback.
                    if active:
                        self._db.execute('ROLLBACK')
                    if self._db.in_transaction:
                        raise RuntimeError('rollback incomplete')
                except BaseException as rollback_error:
                    raise c.LedgerError('DURABILITY_UNKNOWN', 'cannot confirm transaction rollback', 'unknown') from rollback_error
            elif attempted_commit:
                raise c.LedgerError('DURABILITY_UNKNOWN', 'commit outcome unavailable', 'unknown') from exc
            if isinstance(exc, c.LedgerError):
                exc.commit_state = state
                if details is not None:
                    exc.details = details
                raise
            if isinstance(exc, sqlite3.Error):
                native = getattr(exc, 'sqlite_errorcode', 0) & 255
                if native in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CONSTRAINT):
                    code = 'INTEGRITY_FAILURE'
                else:
                    code = 'BUSY' if _busy(exc) and state == 'not_committed' else 'IO_ERROR'
            else:
                code = 'IO_ERROR' if isinstance(exc, OSError) else 'INTERNAL_ERROR'
            raise c.LedgerError(code, 'ledger operation failed', state, details) from exc

    @staticmethod
    def _converge(objects, identity, kind, value):
        c.require(identity not in objects or objects[identity] == (kind, value),
                  'owned ID has different immutable record', 'IDENTITY_CONFLICT')


def _check_replay_records(op, body, incoming, incoming_ops, objects, operations):
    def check(kind, identity, expected, generated_time=False):
        stored = objects.get(identity)
        c.require(stored is not None and stored[0] == kind,
                  'replay record missing or wrong kind', 'INTEGRITY_FAILURE')
        actual = stored[1]
        if generated_time:
            actual = {key: value for key, value in actual.items() if key != 'recorded_at'}
        c.require(actual == expected, 'replay record differs from original input', 'INTEGRITY_FAILURE')

    kind = op['operation_kind']
    if kind == 'create_artifact':
        result_id = body['artifact']['artifact_id']
        check('artifact', result_id, body['artifact'], True)
    elif kind == 'append_version':
        result_id = body['version']['version_id']
        check('version', result_id, body['version'], True)
    else:
        result_id = body['import_receipt_id']
        receipt = objects.get(result_id)
        c.require(receipt is not None and receipt[0] == 'import_receipt',
                  'replay receipt missing', 'INTEGRITY_FAILURE')
        c.require(receipt[1]['imported_artifact_refs'] == sorted(
            identity for identity, (k, _) in incoming.items() if k == 'artifact'),
            'replay receipt artifact coverage differs', 'INTEGRITY_FAILURE')
    c.require(op['result_ref'] == result_id, 'replay result identity differs', 'INTEGRITY_FAILURE')
    for identity, (object_kind, value) in incoming.items():
        check(object_kind, identity, value,
              kind == 'append_version' and object_kind == 'provenance_link')
    for identity, value in incoming_ops.items():
        c.require(operations.get(identity) == value,
                  'replay historical operation differs', 'INTEGRITY_FAILURE')


def _history(objects, artifact_id, artifact):
    versions = [value for identity, (kind, value) in sorted(objects.items())
                if kind == 'version' and value['artifact_id'] == artifact_id]
    ids = {value['version_id'] for value in versions}
    provenance = [value for identity, (kind, value) in sorted(objects.items())
                  if kind == 'provenance_link' and value['subject_version_ref'] in ids]
    return dict(artifact=artifact, versions=versions, provenance_links=provenance)


def initialize(path):
    return Ledger(*storage.initialize_connection(path))


def open(path):
    return _open(path)


def _open(path, *, selection=None):
    return Ledger(*storage.open_connection(path, selection))
