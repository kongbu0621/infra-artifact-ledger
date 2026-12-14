"""USAGE §8. Only the application knows the meaning of the sample Blob."""
import json
from pathlib import Path
import re
import tempfile
from typing import NamedTuple
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize

if __package__:
    from . import acceptance_helpers as h
    from . import installed_walkthrough as walkthrough
else:
    import acceptance_helpers as h
    import installed_walkthrough as walkthrough


CONTENT = b"sample-A"
IDENTITY = ("sample-store", "item-7", "rev-2")


def sample(version):
    return h.encode(dict(store="sample-store", object_id="item-7", version=version,
                         byte_length=len(CONTENT), digest=h.digest(CONTENT)))


class ExpectedObject(NamedTuple):
    identity: tuple[str, str, str]
    byte_length: int
    sha256: str


def read_sample(raw, original_digest) -> ExpectedObject:
    """The digest is retained by the consumer before the transfer."""
    if type(raw) is not bytes:
        raise ValueError("expected immutable sample bytes")
    if h.digest(raw) != original_digest:
        raise ValueError("unexpected sample digest")

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate field")
        return fields

    record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    # This fixed shape belongs to this example only. Ledger stores opaque bytes.
    fields = {"store", "object_id", "version", "byte_length", "digest"}
    if not isinstance(record, dict) or record.keys() != fields:
        raise ValueError("unexpected sample fields")
    identity = (record["store"], record["object_id"], record["version"])
    if any(not isinstance(s, str) or not s or re.search(r"[\ud800-\udfff]", s) for s in identity):
        raise ValueError("invalid object identity")
    if type(record["byte_length"]) is not int or record["byte_length"] < 0:
        raise ValueError("invalid byte length")
    digest = record["digest"]
    if (not isinstance(digest, dict) or digest.keys() != {"algorithm", "value"}
            or digest["algorithm"] != "sha256" or not isinstance(digest["value"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest["value"])):
        raise ValueError("invalid object digest")
    return ExpectedObject(identity, record["byte_length"], digest["value"])


def checked_content(record: ExpectedObject, identity, data):
    """Compare an independently observed object and return the very bytes checked."""
    if data is None:
        raise ValueError("unavailable")
    if type(data) is not bytes:
        raise ValueError("expected immutable bytes")
    if identity != record.identity:
        raise ValueError("identity mismatch")
    if len(data) != record.byte_length:
        raise ValueError("length mismatch")
    if h.digest(data)["value"] != record.sha256:
        raise ValueError("digest mismatch")
    return data


def read_selected_blob(target, manifest, key, retained):
    """Compare the validated Manifest and requested key with the original selection."""
    matches = [entry for entry in manifest["entries"] if entry["entry_key"] == key]
    if len(matches) != 1:
        return {"entry_key"}, None
    entry, = matches
    found = dict(manifest_ref=manifest["manifest_ref"], digest=manifest["digest"], **entry)
    differences = {field for field, value in found.items() if retained.get(field) != value}
    if differences:
        return differences, None
    return set(), target.read_blob(entry["blob_ref"])


class ExternalPayloadExample(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def export_versions(self, name, first, second):
        # Keep timestamps identical across the independent synthetic sources.
        with initialize(self.root / name) as source, patch(
                "infra_artifact_ledger.service._now", return_value="2026-01-01T00:00:00Z"):
            source.execute(h.encode(h.create()))
            for request, payloads in (first, second):
                result = source.execute(h.encode(request), payloads=payloads)
                operation = walkthrough.operation(source, request)
                saved = operation["idempotency_record"]
                walkthrough.check_operation(saved, request)
                walkthrough.check_write_receipt(result, request, False, saved)
            return h.import_kwargs(source.export_bundle()), operation

    def export(self, name, raw):
        # Distinct v2 keys isolate the Blob conflict from operation history.
        first = h.append("v1", sample("rev-1"))
        second = h.append("v2", raw, ["version:quarterly-v1"], key="append-" + name)
        bundle, _ = self.export_versions(name, first, second)
        return bundle

    def import_once(self, target, request, transport):
        result = target.execute(request, **transport)
        original = json.loads(request)
        operation = walkthrough.operation(target, original)
        walkthrough.check_write_receipt(result, original, False, operation["idempotency_record"])
        self.assertEqual(operation["result"]["import_receipt_id"], result["result_ref"])
        self.assertEqual(operation["result"]["imported_artifact_refs"], [h.ARTIFACT])
        return operation

    def read_back(self, target):
        version = target.get_record("version", "version:quarterly-v2")
        self.assertEqual(version["version_id"], "version:quarterly-v2")
        self.assertEqual(version["artifact_id"], h.ARTIFACT)
        self.assertEqual(version["content_root_ref"], "root:quarterly-v2")
        root = target.get_record("content_root", version["content_root_ref"])
        self.assertEqual(root, dict(content_root_ref="root:quarterly-v2", kind="blob",
                                    blob_ref="blob:quarterly-v2"))
        return target.read_blob(root["blob_ref"])

    def test_import_identity_and_content_conflicts_are_distinct(self):
        original, other = sample("rev-2"), sample("rev-9")
        self.assertEqual(len(original), len(other))
        a, b = self.export("source-a", original), self.export("source-b", other)
        original_request = h.import_request("a")
        first, separate = h.encode(original_request), h.encode(h.import_request("b"))
        with initialize(self.root / "target") as target, initialize(self.root / "other") as second:
            saved = self.import_once(target, first, a)
            self.import_once(second, separate, b)
            before = target.verify()
            self.assertEqual(second.verify(), before)
            self.assertEqual(target.get_history(h.ARTIFACT), second.get_history(h.ARTIFACT))
            self.assertEqual(self.read_back(second), other)
            with self.assertRaisesRegex(ValueError, "unexpected sample digest"):
                read_sample(self.read_back(second), h.digest(original))
            fingerprint = saved["idempotency_record"]["request_fingerprint"]
            stale = h.encode(dict(original_request, request_fingerprint=fingerprint))
            for request, transport, code in (
                    (first, b, "IDEMPOTENCY_CONFLICT"),
                    (separate, b, "IDENTITY_CONFLICT"),
                    (first, dict(b, descriptor=a["descriptor"]), "INTEGRITY_FAILURE"),
                    (stale, b, "INVALID_INPUT")):
                with self.subTest(code=code):
                    with self.assertRaises(LedgerError) as error:
                        target.execute(request, **transport)
                    self.assertEqual((error.exception.code, error.exception.commit_state), (code, "not_committed"))
                    self.assertEqual(target.verify(), before)
                    self.assertEqual(self.read_back(target), original)
            replay = target.execute(first, **a)
            walkthrough.check_write_receipt(replay, original_request, True, saved["idempotency_record"])
            self.assertEqual(walkthrough.operation(target, original_request), saved)
            self.assertEqual(target.verify(), before)

    def test_reused_root_replay_does_not_identify_the_original_manifest(self):
        raw = sample("rev-2")
        first, payloads = h.append("v1", raw)
        body = first["body"]
        ref, = payloads
        other = "blob:alias"
        # Four keys, two distinct BlobRefs, one byte sequence.
        payloads[other] = raw
        body["blobs"].append(dict(body["blobs"][0], blob_ref=other))
        key = "e\u0301"
        entries = [dict(entry_key=k, blob_ref=r) for k, r in
                   (("A", ref), ("a", ref), ("é", other), (key, ref))]
        original = "manifest:original"
        retained = dict(manifest_ref=original, digest=h.digest(walkthrough.encoded({"entries": entries})),
                        entry_key=key, blob_ref=ref)
        root_id = body["version"]["content_root_ref"]
        second, _ = h.append("v2", b"", ["version:quarterly-v1"])
        second["body"].update(content_roots=[], blobs=[])
        second["body"]["version"]["content_root_ref"] = root_id
        request = h.encode(second)

        saved = None
        rebound = entries[:-1] + [dict(entry_key=key, blob_ref=other)]
        for name, manifest_id, ordered, differences in (
                ("original", original, entries, set()),
                ("renamed", "manifest:other", entries, {"manifest_ref"}),
                ("reordered", original, entries[::-1], {"digest"}),
                ("rebound", original, rebound, {"digest", "blob_ref"})):
            with self.subTest(name=name), initialize(self.root / name) as target:
                root = dict(content_root_ref=root_id, kind="manifest", manifest_ref=manifest_id)
                digest = h.digest(walkthrough.encoded({"entries": ordered}))
                manifest = dict(manifest_ref=manifest_id, entries=ordered, digest=digest)
                request_v1 = dict(first, body=dict(body, content_roots=[root], manifests=[manifest]))
                bundle, source_op = self.export_versions("source-" + name, (request_v1, payloads), (second, {}))
                if name == "original":
                    saved = source_op
                self.assertEqual(source_op, saved)
                self.import_once(target, h.encode(h.import_request()), bundle)
                summary = target.verify()
                self.assertEqual(summary["verified_blob_count"], 2)
                self.assertEqual(summary["verified_byte_length"], 2 * len(raw))

                self.assertEqual(walkthrough.operation(target, second), saved)
                replay = target.execute(request, payloads={})
                walkthrough.check_write_receipt(replay, second, True, saved["idempotency_record"])

                version = target.get_record("version", replay["result_ref"])
                self.assertEqual(version, saved["result"])
                restored = target.get_record("content_root", version["content_root_ref"])
                self.assertEqual(restored, root)
                actual = target.get_record("manifest", restored["manifest_ref"])
                self.assertEqual(actual, manifest)
                self.check_selection(target, actual, key, retained, differences, raw)
                if name == "original":
                    # The other valid selection has identical bytes but requires a different call.
                    alternate = dict(retained, entry_key="é", blob_ref=other)
                    self.check_selection(target, actual, "é", alternate, set(), raw)
                    uppercase = dict(retained, entry_key="A")
                    self.check_selection(target, actual, "a", uppercase, {"entry_key"}, raw)
                    self.check_selection(target, actual, "missing", retained, {"entry_key"}, raw)
                    for missing in retained:
                        with self.subTest(missing=missing):
                            partial = {k: v for k, v in retained.items() if k != missing}
                            self.check_selection(target, actual, key, partial, {missing}, raw)
                else:
                    # Separate control, outside the consumer path: the bytes still match.
                    control, = [e["blob_ref"] for e in ordered if e["entry_key"] == key]
                    self.assertEqual(target.read_blob(control), raw)
                self.assertEqual(target.verify(), summary)

    def check_selection(self, target, manifest, key, retained, differences, raw):
        with patch.object(target, "read_blob", wraps=target.read_blob) as read:
            changed, data = read_selected_blob(target, manifest, key, retained)
        self.assertEqual(changed, differences)
        if differences:
            read.assert_not_called()
            self.assertIsNone(data)
        else:
            read.assert_called_once_with(retained["blob_ref"])
            self.assertIs(type(data), bytes)
            self.assertEqual(data, raw)

    def test_matching_blob_digest_does_not_resolve_ambiguous_json(self):
        raw = sample("rev-2").replace(b'"version":', b'"version":"rev-9","version":')
        with initialize(self.root / "target") as target:
            self.import_once(target, h.encode(h.import_request()), self.export("source", raw))
            target.verify()
            restored = self.read_back(target)
            self.assertEqual(restored, raw)
            with self.assertRaisesRegex(ValueError, "duplicate field"):
                read_sample(restored, h.digest(raw))

    def test_check_sample_fields_before_using_the_object_reference(self):
        raw = sample("rev-2")
        valid = json.loads(raw)
        digest = valid["digest"]
        # A different serialization is valid only against its own retained digest.
        formatted = json.dumps(valid, sort_keys=True, indent=2).encode()
        self.assertEqual(read_sample(formatted, h.digest(formatted)), read_sample(raw, h.digest(raw)))
        with self.assertRaisesRegex(ValueError, "unexpected sample digest"):
            read_sample(formatted, h.digest(raw))
        with self.assertRaisesRegex(ValueError, "immutable"):
            read_sample(bytearray(raw), h.digest(raw))

        def reject(value, reason):
            encoded = json.dumps(value).encode()
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, reason):
                read_sample(encoded, h.digest(encoded))

        for missing in valid:
            reject({k: v for k, v in valid.items() if k != missing}, "sample fields")
        for value in (None, [], dict(valid, object_version="rev-9"), dict(valid, extra=float("nan"))):
            reject(value, "sample fields")
        for value in (None, "", 1, "\ud800"):
            reject(dict(valid, version=value), "object identity")
        for value in (None, [], {}, dict(digest, extra=True), dict(digest, algorithm="other"),
                      dict(digest, value=0), dict(digest, value="f" * 63),
                      dict(digest, value="g" * 64), dict(digest, value="F" * 64)):
            reject(dict(valid, digest=value), "object digest")
        duplicate = raw.replace(b'"value":', b'"value":"other","value":')
        with self.assertRaisesRegex(ValueError, "duplicate field"):
            read_sample(duplicate, h.digest(duplicate))

    def test_zero_length_is_valid_and_does_not_mean_missing(self):
        empty = dict(json.loads(sample("rev-2")), byte_length=0, digest=h.digest(b""))
        raw = h.encode(empty)
        record = read_sample(raw, h.digest(raw))
        self.assertEqual(checked_content(record, IDENTITY, b""), b"")
        with self.assertRaisesRegex(ValueError, "unavailable"):
            checked_content(record, IDENTITY, None)
        for length in (False, 0.0, -1):
            raw = h.encode(dict(empty, byte_length=length))
            with self.subTest(length=length), self.assertRaisesRegex(ValueError, "invalid byte length"):
                read_sample(raw, h.digest(raw))

    def test_object_identity_and_bytes_after_import(self):
        raw = sample("rev-2")
        with initialize(self.root / "target") as target:
            self.import_once(target, h.encode(h.import_request()), self.export("source", raw))
            target.verify()
            record = read_sample(self.read_back(target), h.digest(raw))
        for identity, data, reason in (
                (IDENTITY, None, "unavailable"), (IDENTITY, b"", "length"),
                (IDENTITY, bytearray(CONTENT), "immutable"),
                (("other", "item-7", "rev-2"), CONTENT, "identity"),
                (("sample-store", "item-8", "rev-2"), CONTENT, "identity"),
                (("sample-store", "item-7", "rev-1"), CONTENT, "identity"),
                (IDENTITY, CONTENT + b"!", "length"), (IDENTITY, b"sample-B", "digest")):
            with self.subTest(identity=identity, data=data), self.assertRaisesRegex(ValueError, reason):
                checked_content(record, identity, data)
        self.assertIs(checked_content(record, IDENTITY, CONTENT), CONTENT)
