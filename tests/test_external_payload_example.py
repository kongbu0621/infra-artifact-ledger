"""USAGE §8. Only the application knows the meaning of the sample Blob."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from infra_artifact_ledger import LedgerError, initialize

if __package__:
    from . import acceptance_helpers as h
else:
    import acceptance_helpers as h


CONTENT = b"sample-A"
IDENTITY = ("sample-store", "item-7", "rev-2")


def sample(version):
    return h.encode(dict(store="sample-store", object_id="item-7", version=version,
                         byte_length=len(CONTENT), digest=h.digest(CONTENT)))


def read_sample(raw, original_digest):
    """The digest is retained by the consumer before the transfer."""
    if h.digest(raw) != original_digest:
        raise ValueError("unexpected sample digest")

    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("duplicate field")
        return fields

    record = json.loads(raw.decode("utf-8"), object_pairs_hook=unique_fields)
    if any(not isinstance(record[key], str) or not record[key] for key in ("store", "object_id", "version")):
        raise ValueError("invalid object identity")
    if type(record["byte_length"]) is not int or record["byte_length"] < 0:
        raise ValueError("invalid byte length")
    return record


def checked_content(record, identity, data):
    """Compare an independently observed object and return the very bytes checked."""
    if data is None:
        raise ValueError("unavailable")
    if type(data) is not bytes:
        raise ValueError("expected immutable bytes")
    if identity != (record["store"], record["object_id"], record["version"]):
        raise ValueError("identity mismatch")
    if len(data) != record["byte_length"]:
        raise ValueError("length mismatch")
    if h.digest(data) != record["digest"]:
        raise ValueError("digest mismatch")
    return data


class ExternalPayloadExample(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)

    def export(self, name, raw):
        # Make the two histories identical, including their timestamps. Give
        # distinct v2 writes distinct keys so only the Blob record conflicts.
        with initialize(self.root / name) as source, patch(
                "infra_artifact_ledger.service._now", return_value="2026-01-01T00:00:00Z"):
            source.execute(h.encode(h.create()))
            first, payloads = h.append("v1", sample("rev-1"))
            source.execute(h.encode(first), payloads=payloads)
            second, payloads = h.append("v2", raw, ["version:quarterly-v1"], key="append-" + name)
            source.execute(h.encode(second), payloads=payloads)
            return h.import_kwargs(source.export_bundle())

    def read_back(self, target):
        version = target.get_record("version", "version:quarterly-v2")
        self.assertEqual(version["artifact_id"], h.ARTIFACT)
        self.assertEqual(version["content_root_ref"], "root:quarterly-v2")
        root = target.get_record("content_root", version["content_root_ref"])
        self.assertEqual((root["kind"], root["blob_ref"]), ("blob", "blob:quarterly-v2"))
        return target.read_blob(root["blob_ref"])

    def test_import_identity_and_content_conflicts_are_distinct(self):
        original, other = sample("rev-2"), sample("rev-9")
        self.assertEqual(len(original), len(other))
        a, b = self.export("source-a", original), self.export("source-b", other)
        original_request = h.import_request("a")
        first, separate = h.encode(original_request), h.encode(h.import_request("b"))
        with initialize(self.root / "target") as target, initialize(self.root / "other") as second:
            receipt = target.execute(first, **a)
            second.execute(separate, **b)
            before = target.verify()
            self.assertEqual(second.verify(), before)
            self.assertEqual(target.get_history(h.ARTIFACT), second.get_history(h.ARTIFACT))
            self.assertEqual(self.read_back(second), other)
            with self.assertRaisesRegex(ValueError, "unexpected sample digest"):
                read_sample(self.read_back(second), h.digest(original))
            saved = target.get_operation(original_request["idempotency_scope_ref"], "import_bundle",
                                         original_request["idempotency_key"])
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
            self.assertEqual(target.execute(first, **a), dict(receipt, replayed=True))
            self.assertEqual(target.verify(), before)

    def test_matching_blob_digest_does_not_resolve_ambiguous_json(self):
        raw = sample("rev-2").replace(b'"version":', b'"version":"rev-9","version":')
        with initialize(self.root / "target") as target:
            target.execute(h.encode(h.import_request()), **self.export("source", raw))
            target.verify()
            restored = self.read_back(target)
            self.assertEqual(restored, raw)
            with self.assertRaisesRegex(ValueError, "duplicate field"):
                read_sample(restored, h.digest(raw))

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
            target.execute(h.encode(h.import_request()), **self.export("source", raw))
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
