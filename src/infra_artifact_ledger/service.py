"""Public operations and their transaction, identity and content guarantees."""

from collections.abc import Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import re
import sqlite3

from .errors import LedgerError
from ._checkpoints import CheckpointInterrupted, checkpoint
from .fingerprint import canonical_bytes, request_fingerprint
from .portable import decode_bundle, encode_bundle
from .records import KINDS
from .sqlite_store import MetadataSample, SQLiteStore, reference_rows
from .validation import (MAX_BLOB, MAX_JSON, MAX_PAYLOAD, check_payload,
                         content_blob_refs, parse_json, validate_metadata,
                         validate_operation_query, validate_record, validate_request)


_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{2,255}\Z")
_RESULT_KIND = {"create_artifact": "artifact", "append_version": "version", "import_bundle": "import_receipt"}
_MAX_COUNT = 9007199254740991


class _RejectedReplayInput(LedgerError):
    """Invalid transport input is rejected without disputing an older commit."""


def _identity(value):
    if type(value) is not str or _ID.fullmatch(value) is None:
        raise LedgerError("INVALID_INPUT", "Expected a StableId string.")


def _error(error, state):
    if isinstance(error, CheckpointInterrupted):
        raise error
    if isinstance(error, LedgerError):
        return LedgerError(error.code, error.message, state, error.details)
    if isinstance(error, sqlite3.Error):
        code = getattr(error, "sqlite_errorcode", 0) & 255
        if code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
            return LedgerError("BUSY", "The local Ledger is busy; retry the same request later.", state)
        if code in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB, sqlite3.SQLITE_CONSTRAINT):
            return LedgerError("INTEGRITY_FAILURE", "Stored Ledger integrity validation failed.", state)
        return LedgerError("IO_ERROR", "SQLite could not complete the local Ledger operation.", state)
    if isinstance(error, OSError):
        return LedgerError("IO_ERROR", "Local Ledger I/O failed.", state)
    return LedgerError("INTERNAL_ERROR", "The Ledger operation failed internally.", state)


def _tuple(record):
    return record["idempotency_scope_ref"], record["operation_kind"], record["idempotency_key"]


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _record_map(metadata):
    return {record[field]: (kind, record) for kind, (collection, field) in KINDS.items()
            for record in metadata.get(collection, [])}


def _response_size(data):
    envelope = {"status": "OK", "commit_state": "not_applicable", "data": data}
    raw = canonical_bytes(envelope) + b"\n"
    if len(raw) > MAX_JSON:
        raise LedgerError("RESOURCE_LIMIT", "Ordinary response exceeds the 8 MiB JSON limit.",
                          details={"limit": "response_json_bytes"})
    # Individually valid writes can accumulate into an oversized read document.
    # Apply the same node/depth limits to the complete public response envelope.
    parse_json(raw, limit=MAX_JSON, label="ordinary response")
    return data


class Ledger:
    """A thread-bound local handle; each execute is its own transaction."""

    def __init__(self, store):
        self._store = store
        self._operation_rows = None

    def __enter__(self):
        if self._store.closed:
            raise LedgerError("IO_ERROR", "Ledger handle is closed.", "not_applicable")
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            self.close()
        except BaseException:
            if exc_value is None:
                raise
            # Cleanup must not replace the operation's known commit state or
            # its recovery identity. This includes non-Ledger exceptions from
            # the caller's with block, which the context manager must preserve.
            BaseException.add_note(exc_value, "Ledger connection cleanup also failed.")
        return False

    def close(self):
        self._operation_rows = None
        try:
            self._store.close()
        except Exception as error:
            raise _error(error, "not_applicable") from error

    def _check_location(self):
        # Path metadata remains available to the CLI after connection close.
        try:
            self._store.check_database()
        except OSError as error:
            raise LedgerError("IO_ERROR", "The selected database location changed.", "not_applicable") from error

    @contextmanager
    def _read(self):
        began = False
        try:
            began = not self._store.connection.in_transaction
            self._store.begin()
            try:
                yield
                self._check_location()
            except BaseException as primary:
                # Give an interrupted ROLLBACK the same cleanup path on a
                # failed lookup as on a hit, without replacing the read error.
                try:
                    if self._store.connection.in_transaction:
                        self._store.rollback()
                except BaseException:
                    BaseException.add_note(primary, "Initial read transaction cleanup failed.")
                raise
            self._store.rollback()
            self._check_location()
        except BaseException as error:
            if began:
                try:
                    if self._store.connection.in_transaction:
                        self._store.rollback()
                except BaseException:
                    BaseException.add_note(error, "Read transaction cleanup also failed; close the handle before continuing.")
            if not isinstance(error, Exception):
                raise
            raise _error(error, "not_applicable") from error

    def _metadata(self, sample=None):
        metadata = self._store.metadata() if sample is None else self._store.metadata(sample)
        try:
            validate_metadata(metadata)
        except LedgerError as error:
            raise LedgerError("INTEGRITY_FAILURE", "Stored metadata is invalid: " + error.message,
                              details=error.details) from error
        return metadata

    def _record(self, kind, identity):
        row = self._store.record(identity)
        if row is None or row[0] != kind:
            raise LedgerError("NOT_FOUND", "The requested typed record does not exist.")
        try:
            validate_record(kind, row[1])
            if row[1][KINDS[kind][1]] != identity:
                raise LedgerError("INTEGRITY_FAILURE", "Stored identity differs from its record index.")
        except LedgerError as error:
            raise LedgerError("INTEGRITY_FAILURE", "Stored record is invalid: " + error.message) from error
        return row[1]

    def get_record(self, kind, id):
        with self._read():
            if type(kind) is not str or kind not in KINDS:
                raise LedgerError("INVALID_INPUT", "Unknown record kind.")
            _identity(id)
            return _response_size(self._record(kind, id))

    def get_history(self, artifact_id):
        with self._read():
            _identity(artifact_id)
            # A missing Artifact may still have versions or a create receipt.
            # Validate the snapshot before treating the lookup as a clean miss.
            metadata = self._metadata()
            artifact = self._record("artifact", artifact_id)
            versions = [record for record in metadata["versions"] if record["artifact_id"] == artifact_id]
            version_ids = {record["version_id"] for record in versions}
            provenance = [record for record in metadata["provenance_links"]
                          if record["subject_version_ref"] in version_ids]
            return _response_size({"artifact": artifact, "versions": versions, "provenance_links": provenance})

    def get_operation(self, scope, kind, key):
        with self._read():
            previous, self._operation_rows = self._operation_rows, None
            query = {"idempotency_scope_ref": scope, "operation_kind": kind, "idempotency_key": key}
            validate_operation_query(query)
            record = self._store.operation(scope, kind, key)
            if record is None:
                # A displaced lookup key can hide a committed request. Check
                # the receipt rows in this snapshot without reading payloads.
                for stored in self._store.operation_records():
                    try:
                        validate_record("idempotency_record", stored)
                    except LedgerError as error:
                        raise LedgerError("INTEGRITY_FAILURE", "Stored successful operation is invalid.") from error
                    if _tuple(stored) == (scope, kind, key):
                        raise LedgerError("INTEGRITY_FAILURE", "Operation lookup missed a stored receipt.")
                raise LedgerError("NOT_FOUND", "No successful operation with this identity was found.")
            # Only the validation of byte-for-byte unchanged metadata is
            # reusable. The operation, result and response are always fresh.
            if previous is None or not self._store.matches_metadata(previous):
                previous = None
                sample = MetadataSample()
                self._metadata(sample)
                if sample.rows is not None:
                    previous = tuple(sample.rows)
            if _tuple(record) != (scope, kind, key):
                raise LedgerError("INTEGRITY_FAILURE", "Operation identity differs from its stored index.")
            result = self._record(_RESULT_KIND[kind], record["result_ref"])
            response = _response_size({"idempotency_record": record, "result": result})
        # Publish only after successful rollback and final location checks.
        self._operation_rows = previous
        return response

    def _blob(self, record):
        try:
            data = self._store.payload(record["blob_ref"], MAX_BLOB)
            check_payload(record, data)
            return data
        except LedgerError as error:
            raise LedgerError("INTEGRITY_FAILURE", "Persisted Blob is not intact: " + error.message,
                              details={"blob_ref": record["blob_ref"]}) from error

    def read_blob(self, blob_ref):
        with self._read():
            _identity(blob_ref)
            return self._blob(self._record("blob", blob_ref))

    def _verify_indexes(self, metadata):
        expected = set()
        for kind, (collection, _) in KINDS.items():
            for record in metadata.get(collection, []):
                checkpoint()
                expected.update(reference_rows(kind, record))
        if expected != set(self._store.execute("SELECT source_id,field,target_id FROM refs")):
            raise LedgerError("INTEGRITY_FAILURE", "Stored reference indexes differ from immutable records.")
        # A collection-level set comparison loses the relationship between a
        # SQL row and its own JSON: exchanging two valid record bodies leaves
        # both sets unchanged. Check each index against the body in that row.
        for identity, kind, raw in self._store.execute("SELECT id,kind,data FROM records"):
            checkpoint()
            record = self._store._decode(raw)
            if kind not in KINDS or record.get(KINDS[kind][1]) != identity:
                raise LedgerError("INTEGRITY_FAILURE", "Stored owned identity index differs from its immutable record.")
        for scope, kind, key, result_ref, raw in self._store.execute(
            "SELECT scope,kind,key,result_ref,data FROM operations"
        ):
            checkpoint()
            record = self._store._decode(raw)
            if (scope, kind, key, result_ref) != (
                record.get("idempotency_scope_ref"), record.get("operation_kind"),
                record.get("idempotency_key"), record.get("result_ref")
            ):
                raise LedgerError("INTEGRITY_FAILURE", "Stored operation index differs from its immutable record.")
        if {record["blob_ref"] for record in metadata["blobs"]} != {
            row[0] for row in self._store.execute("SELECT blob_ref FROM payloads")
        }:
            raise LedgerError("INTEGRITY_FAILURE", "Stored payload coverage differs from Blob records.")

    def _check_remaining_blobs(self, fail_integrity):
        # Metadata decoding failed. Visit readable rows in the same snapshot
        # without trusting the partial metadata or materializing all payloads.
        for identity in self._store.verification_blob_keys():
            if identity is None or not _ID.fullmatch(identity):
                fail_integrity("blob", LedgerError("INTEGRITY_FAILURE", "Invalid stored Blob identity."))
                continue
            try:
                self._blob(self._record("blob", identity))
                checkpoint()
            except Exception as error:
                fail_integrity(identity, error)

    def verify(self):
        with self._read():
            failures = []
            failure_count = 0

            def fail(location, reason):
                nonlocal failure_count
                failure_count += 1
                if len(failures) < 100:
                    failures.append({"location": location, "reason": reason})

            def fail_integrity(location, error):
                public = _error(error, "not_applicable")
                if public.code != "INTEGRITY_FAILURE":
                    raise public from error
                fail(location, public.message)

            def verification_error():
                return LedgerError("INTEGRITY_FAILURE", "Ledger verification failed.",
                                   details={"failures": failures, "truncated": failure_count > 100})

            try:
                metadata = self._store.metadata()
            except Exception as error:
                fail_integrity("metadata", error)
                # A malformed record need not prevent inspecting other Blobs.
                # Never start a new transaction or retry a failed SQLite read.
                if isinstance(error, LedgerError) and self._store.connection.in_transaction:
                    try:
                        self._check_remaining_blobs(fail_integrity)
                    except sqlite3.Error as scan_error:
                        fail_integrity("blobs", scan_error)
                raise verification_error() from error
            try:
                validate_metadata(metadata)
            except LedgerError as error:
                fail("metadata", error.message)
            try:
                self._verify_indexes(metadata)
            except (KeyError, TypeError) as error:
                fail("indexes", str(error))
            except Exception as error:
                fail_integrity("indexes", error)
            verified_count = verified_length = 0
            for record in metadata["blobs"]:
                checkpoint()
                identity = record.get("blob_ref")
                location = identity if isinstance(identity, str) and _ID.fullmatch(identity) else "blob"
                try:
                    validate_record("blob", record)
                except (LedgerError, KeyError, TypeError) as error:
                    # These are validation failures in persisted metadata,
                    # even when its field validator uses INVALID_INPUT.
                    fail(location, str(error))
                    continue
                try:
                    data = self._blob(record)
                    checkpoint()
                    verified_count += 1
                    verified_length += len(data)
                    del data
                except (KeyError, TypeError) as error:
                    fail(location, str(error))
                except Exception as error:
                    fail_integrity(location, error)
            if failure_count:
                raise verification_error()
            collections = [collection for collection, _ in KINDS.values()] + ["idempotency_records"]
            counts = {collection: len(metadata[collection]) for collection in collections}
            if max(*counts.values(), verified_length, verified_count) > _MAX_COUNT:
                raise LedgerError("RESOURCE_LIMIT", "Verification count exceeds the exact integer range.")
            return _response_size({"counts": counts, "verified_blob_count": verified_count,
                                   "verified_byte_length": verified_length})

    def export_bundle(self):
        with self._read():
            metadata = self._metadata()
            self._verify_indexes(metadata)
            # Enforce limits before collecting the payload bytes. A large
            # Ledger remains usable even when a whole export no longer fits.
            if len(canonical_bytes(metadata)) > MAX_JSON:
                raise LedgerError("RESOURCE_LIMIT", "Complete metadata exceeds the export JSON limit.")
            if sum(record["byte_length"] for record in metadata["blobs"]) > MAX_PAYLOAD:
                raise LedgerError("RESOURCE_LIMIT", "Complete Ledger payload exceeds the export limit.")
            payloads = {record["blob_ref"]: self._blob(record) for record in metadata["blobs"]}
            return encode_bundle(metadata, payloads)

    @staticmethod
    def _success(operation_record, replayed=False):
        return {"status": "COMMITTED", "commit_state": "committed",
                "operation_kind": operation_record["operation_kind"],
                "result_ref": operation_record["result_ref"], "recorded_at": operation_record["recorded_at"],
                "replayed": replayed}

    @staticmethod
    def _committed_details(record):
        return {name: record[name] for name in ("result_ref", "idempotency_scope_ref", "operation_kind",
                                                "idempotency_key", "recorded_at")}

    def execute(self, request_utf8, *, payloads=None, package=None, descriptor=None):
        """Validate immutable inputs, then recheck and commit one operation."""
        self._operation_rows = None
        operation_record = None
        began = committing = committed = False
        try:
            request = validate_request(parse_json(request_utf8))
            kind = request["operation_kind"]
            metadata = None
            supplied = {}
            if kind == "create_artifact":
                if payloads is not None or package is not None or descriptor is not None:
                    raise LedgerError("INVALID_INPUT", "create_artifact does not accept transport content arguments.")
            elif kind == "append_version":
                if not isinstance(payloads, Mapping) or package is not None or descriptor is not None:
                    raise LedgerError("INVALID_INPUT", "append_version requires only a payloads mapping.")
                # Snapshot mapping entries immediately; bytes themselves are
                # immutable and these exact objects will be inserted.
                supplied = {}
                total = 0
                for ref, data in payloads.items():
                    _identity(ref)
                    if ref in supplied:
                        raise LedgerError("INVALID_INPUT", "Payload mapping repeats a BlobRef.")
                    if type(data) is not bytes:
                        raise LedgerError("INVALID_INPUT", "Payload values must be immutable bytes.")
                    if len(data) > MAX_BLOB:
                        raise LedgerError("RESOURCE_LIMIT", "One payload exceeds the Blob size limit.")
                    total += len(data)
                    if total > MAX_PAYLOAD:
                        raise LedgerError("RESOURCE_LIMIT", "Supplied payloads exceed the per-call limit.")
                    supplied[ref] = data
                announced = {record["blob_ref"]: record for record in request["body"]["blobs"]}
                for ref, data in supplied.items():
                    if ref in announced:
                        check_payload(announced[ref], data)
            else:
                if payloads is not None or type(package) is not bytes or type(descriptor) is not bytes:
                    raise LedgerError("INVALID_INPUT", "import_bundle requires package and descriptor bytes only.")
                metadata, supplied = decode_bundle(package, descriptor)
            fingerprint = request_fingerprint(request, bundle=metadata)
            if "request_fingerprint" in request and request["request_fingerprint"] != fingerprint:
                raise LedgerError("INVALID_INPUT", "Supplied request_fingerprint does not match the request.")
            if self._store.closed:
                raise LedgerError("IO_ERROR", "Ledger handle is closed.")
            # Include an interrupted BEGIN, without owning a preexisting transaction.
            began = not self._store.connection.in_transaction
            self._store.begin(write=True)
            previous = self._store.operation(*_tuple(request))
            if previous is not None:
                try:
                    validate_record("idempotency_record", previous)
                    if _tuple(previous) != _tuple(request):
                        raise LedgerError("INTEGRITY_FAILURE", "Stored operation identity differs from its index.")
                except LedgerError as error:
                    raise LedgerError("INTEGRITY_FAILURE", "Stored successful operation is invalid: " + error.message) from error
                if previous["request_fingerprint"] != fingerprint:
                    raise LedgerError("IDEMPOTENCY_CONFLICT", "The idempotency identity is already bound to a different request.")
                operation_record = previous
                # The prior commit is known even if replay validation finds
                # later content corruption or releasing the lock fails.
                committed = True
                self._check_replay(request, metadata, supplied, previous)
                self._check_location()
                self._store.rollback()
                began = False
                self._check_location()
                return self._success(previous, replayed=True)
            current = self._metadata()
            self._verify_indexes(current)
            recorded_at = _now()
            if kind == "create_artifact":
                additions, new_payloads, historical_ops, result_ref = self._create(request, current, recorded_at)
            elif kind == "append_version":
                additions, new_payloads, historical_ops, result_ref = self._append(request, current, supplied, recorded_at)
            else:
                additions, new_payloads, historical_ops, result_ref = self._import(request, current, metadata, supplied, recorded_at)
            operation_record = {"idempotency_scope_ref": request["idempotency_scope_ref"],
                                "operation_kind": kind, "idempotency_key": request["idempotency_key"],
                                "request_fingerprint": fingerprint, "result_ref": result_ref,
                                "recorded_at": recorded_at}
            for record_kind, record in additions:
                self._store.insert_record(record_kind, record)
            # Record all owned IDs before adding foreign-key references.
            for record_kind, record in additions:
                self._store.insert_references(record_kind, record)
            for blob_ref, data in new_payloads.items():
                self._store.insert_payload(blob_ref, data)
            for historical_record in historical_ops:
                self._store.insert_operation(historical_record)
            self._store.insert_operation(operation_record)
            self._check_location()
            committing = True
            self._store.commit()
            committed = True
            # COMMIT can wait while the caller's name is redirected. Preserve
            # the confirmed outcome and original receipt if the name changed.
            self._check_location()
            return self._success(operation_record)
        except BaseException as error:
            if not isinstance(error, Exception):
                if began:
                    try:
                        if self._store.connection.in_transaction:
                            self._store.rollback()
                    except BaseException:
                        BaseException.add_note(error, "Transaction cleanup also failed; close and query the original identity before retrying.")
                # An interruption is not a success or proof that COMMIT failed.
                raise
            if isinstance(error, _RejectedReplayInput):
                committed = False
            if committed:
                try:
                    if self._store.connection.in_transaction:
                        self._store.rollback()
                except BaseException:
                    BaseException.add_note(error, "Committed transaction cleanup also failed; close the handle before continuing.")
                public = _error(error, "committed")
                # A known commit never becomes BUSY/not_committed/unknown.
                if public.code not in ("INTEGRITY_FAILURE", "IO_ERROR", "INTERNAL_ERROR"):
                    public = LedgerError("INTERNAL_ERROR", public.message, "committed", public.details)
                public.details = {**(public.details or {}), **self._committed_details(operation_record)}
                raise public from error
            if began:
                try:
                    active = self._store.connection.in_transaction
                    if not active and committing:
                        raise RuntimeError("COMMIT outcome cannot be inferred from an inactive transaction")
                    if active:
                        self._store.rollback()
                    if self._store.connection.in_transaction:
                        raise RuntimeError("Rollback did not end the transaction")
                except BaseException as rollback_error:
                    raise LedgerError("DURABILITY_UNKNOWN", "Commit or rollback could not be confirmed; query or retry the original identity.",
                                      "unknown") from rollback_error
            raise _error(error, "not_committed") from error

    def _check_replay(self, request, incoming, supplied, previous):
        current = self._metadata()
        self._verify_indexes(current)
        kind = request["operation_kind"]
        result = self._record(_RESULT_KIND[kind], previous["result_ref"])
        if _tuple(previous) != _tuple(request):
            raise LedgerError("INTEGRITY_FAILURE", "Stored idempotency identity does not match its index.")

        def require_record(record_kind, original, *, without_time=False):
            field = KINDS[record_kind][1]
            try:
                actual = self._record(record_kind, original[field])
            except LedgerError as error:
                if error.code != "NOT_FOUND":
                    raise
                # The original request can require a record that the remaining
                # graph no longer references, e.g. a lost ProvenanceLink.
                raise LedgerError("INTEGRITY_FAILURE", "Committed record is missing or has the wrong type.") from error
            if without_time:
                actual = {key: value for key, value in actual.items() if key != "recorded_at"}
            if actual != original:
                raise LedgerError("INTEGRITY_FAILURE", "Committed metadata differs from the original successful request.")

        if kind == "create_artifact":
            if previous["result_ref"] != request["body"]["artifact"]["artifact_id"]:
                raise LedgerError("INTEGRITY_FAILURE", "Success result differs from the original Artifact identity.")
            require_record("artifact", request["body"]["artifact"], without_time=True)
            refs = set()
        elif kind == "append_version":
            if previous["result_ref"] != request["body"]["version"]["version_id"]:
                raise LedgerError("INTEGRITY_FAILURE", "Success result differs from the original Version identity.")
            require_record("version", request["body"]["version"], without_time=True)
            for record_kind in ("content_root", "blob", "manifest", "provenance_link"):
                for original in request["body"][KINDS[record_kind][0]]:
                    require_record(record_kind, original, without_time=record_kind == "provenance_link")
            refs = content_blob_refs(current, result)
        else:
            if previous["result_ref"] != request["body"]["import_receipt_id"] or result["imported_artifact_refs"] != sorted(
                record["artifact_id"] for record in incoming["artifacts"]
            ):
                raise LedgerError("INTEGRITY_FAILURE", "Success Receipt differs from the original import.")
            for record_kind, (collection, _) in KINDS.items():
                for original in incoming.get(collection, []):
                    require_record(record_kind, original)
            for original in incoming["idempotency_records"]:
                if self._store.operation(*_tuple(original)) != original:
                    raise LedgerError("INTEGRITY_FAILURE", "Imported operation history differs from the original package.")
            refs = {record["blob_ref"] for record in incoming["blobs"]}
        if not supplied.keys() <= refs:
            raise _RejectedReplayInput("INVALID_INPUT", "Payload references are outside the replayed content closure.")
        # Reject bad retransmissions before checking stored bytes, regardless of set order.
        for ref, data in supplied.items():
            record = self._record("blob", ref)
            try:
                check_payload(record, data)
            except LedgerError as error:
                raise _RejectedReplayInput(error.code, error.message, details=error.details) from error
        for ref in refs:
            self._blob(self._record("blob", ref))

    def _create(self, request, current, timestamp):
        record = {**request["body"]["artifact"], "recorded_at": timestamp}
        if record["artifact_id"] in _record_map(current):
            raise LedgerError("IDENTITY_CONFLICT", "Artifact ID is already owned.")
        return [("artifact", record)], {}, [], record["artifact_id"]

    def _append(self, request, current, supplied, timestamp):
        body = request["body"]
        version = {**body["version"], "recorded_at": timestamp}
        existing = _record_map(current)
        artifact = existing.get(version["artifact_id"])
        if artifact is None or artifact[0] != "artifact":
            raise LedgerError("NOT_FOUND", "The Version's Artifact does not exist.")
        additions = [("version", version)]
        for record_kind in ("content_root", "blob", "manifest", "provenance_link"):
            collection, _ = KINDS[record_kind]
            for item in body[collection]:
                record = {**item, "recorded_at": timestamp} if record_kind == "provenance_link" else item
                additions.append((record_kind, record))
        accepted = []
        for record_kind, record in additions:
            identity = record[KINDS[record_kind][1]]
            previous = existing.get(identity)
            if previous is not None:
                if record_kind in ("version", "provenance_link") or previous != (record_kind, record):
                    raise LedgerError("IDENTITY_CONFLICT", "Owned ID has a different immutable record or cannot be reused.")
            else:
                accepted.append((record_kind, record))
        combined = {name: list(value) if isinstance(value, list) else value for name, value in current.items()}
        for record_kind, record in accepted:
            combined[KINDS[record_kind][0]].append(record)
        # Check membership in this version before the whole graph. An extra
        # record is invalid input whether or not another version already uses it.
        refs = content_blob_refs(combined, version)
        all_records = _record_map(combined)
        if any(ref not in all_records or all_records[ref][0] != "blob" for ref in refs):
            raise LedgerError("INTEGRITY_FAILURE", "Version content does not resolve to a Blob.")
        root = all_records[version["content_root_ref"]][1]
        for record in body["content_roots"]:
            if record["content_root_ref"] != version["content_root_ref"]:
                raise LedgerError("INVALID_INPUT", "Append includes an unrelated ContentRoot.")
        for record in body["manifests"]:
            if root["kind"] != "manifest" or record["manifest_ref"] != root["manifest_ref"]:
                raise LedgerError("INVALID_INPUT", "Append includes an unrelated Manifest.")
        if any(record["blob_ref"] not in refs for record in body["blobs"]) or not supplied.keys() <= refs:
            raise LedgerError("INVALID_INPUT", "Append includes content outside the new Version closure.")
        validate_metadata(combined)
        if sum(all_records[ref][1]["byte_length"] for ref in refs) > MAX_PAYLOAD:
            raise LedgerError("RESOURCE_LIMIT", "Version content closure exceeds 256 MiB.")
        missing = min((ref for ref in refs if ref not in existing and ref not in supplied), default=None)
        if missing is not None:
            raise LedgerError("INVALID_INPUT", "Every new Blob requires its immutable payload bytes.",
                              details={"blob_ref": missing})
        for ref, data in supplied.items():
            check_payload(all_records[ref][1], data)
        for ref in refs:
            if ref in existing:
                self._blob(all_records[ref][1])
        new_payloads = {ref: data for ref, data in supplied.items() if ref not in existing}
        return accepted, new_payloads, [], version["version_id"]

    @staticmethod
    def _history(metadata, artifact_id):
        versions = {record["version_id"]: record for record in metadata["versions"]
                    if record["artifact_id"] == artifact_id}
        provenance = {record["provenance_id"]: record for record in metadata["provenance_links"]
                      if record["subject_version_ref"] in versions}
        return versions, provenance

    def _import(self, request, current, incoming, supplied, timestamp):
        existing = _record_map(current)
        input_records = _record_map(incoming)
        receipt_id = request["body"]["import_receipt_id"]
        if receipt_id in existing or receipt_id in input_records:
            raise LedgerError("IDENTITY_CONFLICT", "A new ImportReceipt must use an unowned ID.")
        for artifact in incoming["artifacts"]:
            identity = artifact["artifact_id"]
            if identity in existing:
                if existing[identity] != ("artifact", artifact) or self._history(current, identity) != self._history(incoming, identity):
                    raise LedgerError("IDENTITY_CONFLICT", "Repeated Artifact requires exactly the same complete history.")
        additions = []
        for identity, (kind, record) in input_records.items():
            if identity in existing:
                if existing[identity] != (kind, record):
                    raise LedgerError("IDENTITY_CONFLICT", "Imported owned identity differs from its stored immutable record.")
            else:
                additions.append((kind, record))
        operations = {_tuple(record): record for record in current["idempotency_records"]}
        historical_ops = []
        for record in incoming["idempotency_records"]:
            identity = _tuple(record)
            if identity == _tuple(request):
                raise LedgerError("IDEMPOTENCY_CONFLICT", "Import identity is already used inside the incoming history.")
            if identity in operations:
                if operations[identity] != record:
                    raise LedgerError("IDEMPOTENCY_CONFLICT", "Imported successful operation differs from stored history.")
            else:
                historical_ops.append(record)
        new_payloads = {}
        for ref, data in supplied.items():
            if ref in existing:
                # Same immutable records still require reading the actual
                # persisted bytes. Import never repairs damaged old content.
                persisted = self._blob(existing[ref][1])
                if persisted != data:
                    raise LedgerError("INTEGRITY_FAILURE", "Imported and persisted Blob bytes disagree.")
            else:
                new_payloads[ref] = data
        receipt = {"import_receipt_id": receipt_id,
                   "imported_artifact_refs": sorted(record["artifact_id"] for record in incoming["artifacts"]),
                   "recorded_at": timestamp}
        additions.append(("import_receipt", receipt))
        combined = {name: list(value) if isinstance(value, list) else value for name, value in current.items()}
        for kind, record in additions:
            combined[KINDS[kind][0]].append(record)
        combined["idempotency_records"].extend(historical_ops)
        validate_metadata(combined)
        return additions, new_payloads, historical_ops, receipt_id


def initialize(path):
    """Create a new local Ledger without replacing any existing path."""
    try:
        return Ledger(SQLiteStore.connect(path, create=True))
    except Exception as error:
        raise _error(error, "not_applicable") from error


def open(path):
    """Open an existing, exactly compatible Ledger without migration."""
    return _open(path)


def _open(path, *, selection=None):
    try:
        return Ledger(SQLiteStore.connect(path, selection=selection))
    except Exception as error:
        raise _error(error, "not_applicable") from error
