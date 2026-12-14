"""Run the report guide's standalone checks, including optimized Python."""
import base64
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, Mock, patch

if __package__:
    from . import acceptance_helpers as h
    from . import installed_walkthrough as walkthrough
else:
    import acceptance_helpers as h
    import installed_walkthrough as walkthrough


ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs/REUSE_EXAMPLE.md"


class ReportInputs(unittest.TestCase):
    def test_export_limit_precedes_read_and_bounds_file_growth(self):
        path = MagicMock(spec=Path)
        stream = path.open.return_value.__enter__.return_value
        with patch.object(walkthrough.os, "fstat", return_value=Mock(st_size=4)):
            with self.assertRaisesRegex(AssertionError, "too large"):
                walkthrough.read_export(path, 3, "too large")
            stream.read.assert_not_called()
            stream.read.return_value = b"data"
            self.assertEqual(walkthrough.read_export(path, 4, "too large"), b"data")
            for changed in (b"dat", b"data!"):
                stream.read.return_value = changed
                with self.subTest(changed=changed), self.assertRaisesRegex(AssertionError, "size changed"):
                    walkthrough.read_export(path, 8, "too large")
                stream.read.assert_called_with(5)

    def test_oversized_metadata_is_rejected_before_decoding(self):
        # 8 MiB and 8 MiB + 1 need the same number of Base64 groups, with different padding.
        data = "A" * (4 * (8 * 1024**2 // 3 + 1))
        package = h.encode({"metadata": {"data": data, "byte_length": 0}})
        with patch.object(base64, "b64decode") as decode:
            with self.assertRaisesRegex(AssertionError, "metadata exceeds"):
                walkthrough.report_bundle(package, {}, {})
            decode.assert_not_called()

    def test_json_reaches_the_consumer_without_reserialization(self):
        text = REPORT.read_text(encoding="utf-8")
        first = re.search(r"```json\n(.*?)\n```", text, re.S)[1]
        # A parse/dump cycle would silently discard the first key and the whitespace.
        sample = first.replace("{", '{\n  "profile": "wrong",', 1)
        for newline in ("\n", "\r\n"):
            with self.subTest(newline=newline), tempfile.TemporaryDirectory() as temp:
                work = Path(temp)
                report = work / "report.md"
                report.write_bytes(text.replace(first, sample, 1).replace("\n", newline).encode())
                walkthrough.write_report_inputs(report, work)
                self.assertEqual((work / "create-report.json").read_bytes(),
                                 sample.replace("\n", newline).encode())

    def test_ambiguous_or_incomplete_inputs_fail_before_writing(self):
        text = REPORT.read_text(encoding="utf-8")
        for replacement in ("append-v1.json", "other.json", "omitted"):
            with self.subTest(replacement=replacement), tempfile.TemporaryDirectory() as temp:
                work = Path(temp)
                report = work / "report.md"
                report.write_text(text.replace("`create-report.json`", f"`{replacement}`"), encoding="utf-8")
                with self.assertRaises(ValueError):
                    walkthrough.write_report_inputs(report, work)
                self.assertEqual(list(work.iterdir()), [report])


class ReportResponses(unittest.TestCase):
    def test_import_receipt_must_match_write_and_source(self):
        write = dict(result_ref="receipt:copy", recorded_at="2026-09-20T00:00:00Z")
        refs = ["artifact:report"]
        receipt = dict(import_receipt_id=write["result_ref"], recorded_at=write["recorded_at"],
                       imported_artifact_refs=refs)
        walkthrough.check_import_receipt(receipt, write, refs)
        for changed in (dict(receipt, import_receipt_id="receipt:other"),
                        dict(receipt, recorded_at="2026-09-20T00:00:01Z"),
                        dict(receipt, imported_artifact_refs=[]), dict(receipt, extra=True),
                        *({k: v for k, v in receipt.items() if k != missing} for missing in receipt)):
            with self.subTest(changed=changed), self.assertRaisesRegex(AssertionError, "Import receipt"):
                walkthrough.check_import_receipt(changed, write, refs)

    def test_unicode_line_separators_are_legal_inside_json_strings(self):
        for separator in ("\u0085", "\u2028", "\u2029"):
            with self.subTest(separator=separator):
                raw = ('{"idempotency_key":"left' + separator + 'right"}\n').encode()
                self.assertEqual(walkthrough.cli_response(raw), {"idempotency_key": "left" + separator + "right"})

    def test_response_bytes_must_match_the_single_canonical_line(self):
        for raw in (b'{"a":1,"a":2}\n', b'{"a":2}\r\n', b'{"a":2}', b'{"a":2}\n\n'):
            with self.subTest(raw=raw), self.assertRaises(AssertionError):
                walkthrough.cli_response(raw)

    def test_init_requires_the_advertised_profile_and_integer_schema(self):
        data = dict(profile="bounded-local-v0.1", storage_schema_version=1)
        result = dict(status="OK", commit_state="not_applicable", data=data)
        walkthrough.check_ok("init", result)
        for change in (dict(profile="other"), dict(storage_schema_version=True), dict(storage_schema_version=1.0)):
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, "profile or storage schema"):
                walkthrough.check_ok("init", dict(result, data=dict(data, **change)))
        for invalid in (dict(result, replayed=False), dict(status="OK", commit_state="not_applicable")):
            with self.assertRaisesRegex(AssertionError, "success response"):
                walkthrough.check_ok("export", invalid)

    def test_report_counts_require_integers(self):
        counts = dict(artifacts=1, versions=2, content_roots=2, blobs=2, manifests=0,
                      provenance_links=1, idempotency_records=3, import_receipts=0)
        summary = dict(counts=counts, verified_byte_length=40, verified_blob_count=2)
        walkthrough.check_summary(summary)
        for change in ({"artifacts": True}, {"manifests": False}, {"versions": 2.0}):
            with self.subTest(change=change), self.assertRaises(AssertionError):
                walkthrough.check_summary(dict(summary, counts=dict(counts, **change)))


class ReportExamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        guide = (ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
        report = REPORT.read_text(encoding="utf-8")
        cls.library = re.search(r"```python\n(.*?)\n```", guide, re.S)[1]
        cls.prepare, cls.read, cls.copied = re.findall(
            r'''"\$LEDGER_VENV/bin/python" - <<'PY'\n(.*?)\nPY\n''', report, re.S)

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.run_example(self.prepare)
        walkthrough.write_report_inputs(REPORT, self.work)

    def run_example(self, code, error=None, flags=()):
        # Import the source under test, independently of any installed wheel.
        setup = f"import sys\nsys.path.insert(0, {str(ROOT / 'src')!r})\n"
        run = subprocess.run([sys.executable, "-IB", *flags, "-c", setup + code],
                             cwd=self.work, capture_output=True, text=True, timeout=20)
        if error is None:
            self.assertEqual(run.returncode, 0, run.stderr)
        else:
            self.assertNotEqual(run.returncode, 0)
            self.assertIn(error, run.stderr)

    def test_version_chain_before_first_write(self):
        second = self.work / "append-v2.json"
        request = json.loads(second.read_bytes())
        request["body"]["version"]["parent_version_refs"] = []
        second.write_text(json.dumps(request), encoding="utf-8")
        self.run_example(self.library, "Unexpected report or parent", ("-O",))
        second.write_bytes((self.work / "append-v1.json").read_bytes())
        (self.work / "report-v2.txt").write_bytes((self.work / "report-v1.txt").read_bytes())
        self.run_example(self.library, "Unexpected report or parent", ("-OO",))
        self.assertFalse((self.work / "python-source.sqlite").exists())

    def test_provenance_checked_before_creating_the_database(self):
        second = self.work / "append-v2.json"
        request = json.loads(second.read_bytes())
        link, = request["body"]["provenance_links"]
        wrong_relation = dict(link, relation_ref=dict(link["relation_ref"], namespace="other"))
        wrong_target = dict(link, object=dict(link["object"], ref=request["body"]["version"]["version_id"]))
        for links in ([], [wrong_relation], [wrong_target], [link, dict(link, provenance_id="link:extra")]):
            with self.subTest(links=links):
                request["body"]["provenance_links"] = links
                second.write_text(json.dumps(request), encoding="utf-8")
                self.run_example(self.library, "Expected v2 to be derived from v1", ("-OO",))
                self.assertFalse((self.work / "python-source.sqlite").exists())

    def test_history_must_match_individual_records_and_original_requests(self):
        def body(name):
            return json.loads((self.work / name).read_bytes())["body"]

        artifact = body("create-report.json")["artifact"]
        bodies = [body(f"append-v{n}.json") for n in (1, 2)]
        timestamp = "2026-09-20T00:00:00Z"
        versions = [dict(b["version"], recorded_at=timestamp) for b in bodies]
        link = dict(bodies[1]["provenance_links"][0], recorded_at=timestamp)
        expected = dict(artifact=dict(artifact, recorded_at=timestamp), versions=versions, provenance_links=[link])
        records = {v["version_id"]: v for v in versions}
        records[artifact["artifact_id"]] = expected["artifact"]
        records[link["provenance_id"]] = link
        ledger = Mock()
        ledger.get_record.side_effect = lambda kind, key: records[key]
        ledger.get_history.return_value = expected
        # History is ordered by ID, independently of the order of the requests.
        self.assertEqual(walkthrough.report_history(ledger, artifact, reversed(bodies)), expected)
        for change in (dict(provenance_links=[]), dict(versions=versions[::-1]), dict(versions=versions*2)):
            with self.subTest(change=change), self.assertRaisesRegex(AssertionError, "Library history"):
                ledger.get_history.return_value = dict(expected, **change)
                walkthrough.report_history(ledger, artifact, bodies)
        # Both reads agree but neither matches the original append.
        altered = dict(link, object=dict(link["object"], ref=versions[1]["version_id"]))
        records[link["provenance_id"]] = altered
        ledger.get_history.return_value = dict(expected, provenance_links=[altered])
        with self.assertRaisesRegex(AssertionError, "Stored provenance_link"):
            walkthrough.report_history(ledger, artifact, bodies)

    def test_optimized_library_example(self):
        self.run_example(self.library, flags=("-OO",))
        self.assertTrue((self.work / "python-source.sqlite").is_file())

    def test_cli_first_write_and_replay_require_exact_receipts(self):
        request = json.loads((self.work / "import-report.json").read_bytes())
        for replayed in (False, True):
            result = dict(status="COMMITTED", commit_state="committed", operation_kind="import_bundle",
                          result_ref=request["body"]["import_receipt_id"],
                          recorded_at="2026-09-20T00:00:00Z", replayed=replayed)
            saved = {"recorded_at": result["recorded_at"], "result_ref": result["result_ref"]}
            walkthrough.check_write_receipt(result, request, replayed, saved)
            for change in (dict(replayed=int(replayed)), dict(replayed=not replayed),
                           dict(commit_state="unknown"), dict(recorded_at=None), dict(result_ref="other"),
                           dict(recorded_at="2026-09-20T00:00:01Z")):
                with self.subTest(replayed=replayed, change=change):
                    with self.assertRaisesRegex(AssertionError, "Unexpected write response"):
                        walkthrough.check_write_receipt(dict(result, **change), request, replayed, saved)

    def test_destination_root_points_to_the_other_report(self):
        first, second = (json.loads((self.work / f"append-v{n}.json").read_bytes())["body"]
                         for n in (1, 2))
        version = first["version"]
        other = second["content_roots"][0]["blob_ref"]
        root = dict(first["content_roots"][0], blob_ref=other)
        cli = Mock(return_value={"data": root})
        with self.assertRaisesRegex(AssertionError, "Unexpected content root"):
            walkthrough.read_report(cli, "destination.sqlite", version, first, "copied-v1.txt")
        cli.assert_called_once_with("get", "--db", "destination.sqlite", "--kind", "content_root",
                                    "--id", version["content_root_ref"])

    def test_export_and_replay_use_the_original_files(self):
        # Stub the transport only. The LF and spaces are part of the package digest.
        records = dict(import_receipts=[])
        raw = h.repackage(dict(walkthrough.A1_HEADER, **records), {})["package_utf8"] + b" \n"
        expected = dict(transport_version="0.1.0", package_byte_length=len(raw), package_digest=h.digest(raw))
        request = (self.work / "import-report.json").read_bytes()

        def transfer(response, saved, *, change=None, on_replay=False):
            (self.work / "report-package.json").write_bytes(raw)
            descriptor = json.dumps(saved, indent=2).encode()
            (self.work / "report-package-descriptor.json").write_bytes(descriptor.ljust(4096))
            (self.work / "import-report.json").write_bytes(request)

            def cli(command, *args, replayed=False, **kwargs):
                if command == "export":
                    return {"data": response}
                if command == "write":
                    if change and replayed == on_replay:
                        path = self.work / change
                        path.write_bytes(path.read_bytes() + b" ")
                    return {"replayed": replayed}

            return walkthrough.transfer_report(cli, self.work, request, records, {})

        good = {"descriptor": expected}
        self.assertEqual(transfer(good, expected), {"replayed": False})
        wrong = dict(expected, package_digest=dict(expected["package_digest"], value="0" * 64))
        for response in ({}, dict(good, extra=1), {"descriptor": wrong},
                         {"descriptor": dict(expected, package_byte_length=float(len(raw)))}):
            with self.subTest(response=response), self.assertRaisesRegex(AssertionError, "Export response"):
                transfer(response, expected)
        with self.assertRaisesRegex(AssertionError, "Saved descriptor"):
            transfer(good, wrong)
        with self.assertRaisesRegex(AssertionError, "Export response"):
            transfer({"descriptor": wrong}, wrong)
        for name in ("report-package.json", "report-package-descriptor.json", "import-report.json"):
            for replay in (False, True):
                with self.subTest(name=name, replay=replay):
                    with self.assertRaisesRegex(AssertionError, "Import input changed"):
                        transfer(good, expected, change=name, on_replay=replay)

    def test_invalid_export_stops_before_destination_init(self):
        from infra_artifact_ledger import initialize

        request = (self.work / "import-report.json").read_bytes()
        bodies, operations, payloads = {}, {}, {}
        with initialize(self.work / "source.sqlite") as source:
            create = (self.work / "create-report.json").read_bytes()
            source.execute(create)
            operations["create"] = walkthrough.operation(source, json.loads(create))
            for label in ("v1", "v2"):
                raw = (self.work / f"append-{label}.json").read_bytes()
                original = json.loads(raw)
                bodies[label] = original["body"]
                ref = bodies[label]["blobs"][0]["blob_ref"]
                payloads[ref] = (self.work / f"report-{label}.txt").read_bytes()
                source.execute(raw, payloads={ref: payloads[ref]})
                operations[label] = walkthrough.operation(source, original)
            history = source.get_history(operations["create"]["result"]["artifact_id"])
            package = source.export_bundle()["package_utf8"]
        records = walkthrough.report_records(history, bodies, operations)
        transport = json.loads(package)
        metadata = json.loads(base64.b64decode(transport["metadata"]["data"]))
        self.assertEqual(walkthrough.report_bundle(package, records, payloads), metadata)

        def rejected(raw, reason, descriptor=lambda data: data):
            # Recompute both outer checks so only the intended fault can fail this check.
            expected = dict(transport_version="0.1.0", package_byte_length=len(raw), package_digest=h.digest(raw))
            (self.work / "report-package.json").write_bytes(raw)
            (self.work / "report-package-descriptor.json").write_bytes(descriptor(h.encode(expected)))
            cli = Mock(return_value={"data": {"descriptor": expected}})
            with self.assertRaisesRegex(AssertionError, reason):
                walkthrough.transfer_report(cli, self.work, request, records, payloads)
            self.assertEqual([call.args[0] for call in cli.call_args_list], ["export"])

        for field in ("versions", "content_roots", "blobs", "idempotency_records"):
            with self.subTest(field=field):
                changed = dict(metadata, **{field: metadata[field][::-1]})
                rejected(h.repackage(changed, payloads)["package_utf8"], field)
        omitted = {k: v for k, v in metadata.items() if k != "import_receipts"}
        rejected(h.repackage(omitted, payloads)["package_utf8"], "import_receipts")
        for field in ("contract_version", "contract_status", "schema_id", "theory_baseline"):
            with self.subTest(field=field):
                changed = dict(metadata)
                del changed[field]
                rejected(h.repackage(changed, payloads)["package_utf8"], "metadata header")
        other = dict(metadata["theory_baseline"], commit="0" * 40)
        for changed in (dict(metadata, theory_baseline=other), dict(metadata, extra=True)):
            rejected(h.repackage(changed, payloads)["package_utf8"], "metadata header")
        rejected(h.repackage(metadata, dict(reversed(payloads.items())))["package_utf8"], "transport")
        rejected(h.repackage(metadata, dict.fromkeys(payloads, b"Quarterly report v9\n"))["package_utf8"], "transport")
        bad_digest = dict(transport["metadata"], digest=h.digest(b""))
        rejected(h.encode(dict(transport, metadata=bad_digest)), "transport")
        rejected(b'{"payloads":[],' + h.encode(transport)[1:], "Duplicate field")
        rejected(package, "Duplicate field", lambda data: b'{"package_byte_length":0,' + data[1:])
        rejected(package, "Saved descriptor exceeds", lambda data: data.ljust(4097))
        (self.work / "import-report.json").write_bytes(request + b" ")
        rejected(package, "Import input changed")

    def test_blob_receipt_must_match_the_selected_append(self):
        body = json.loads((self.work / "append-v1.json").read_bytes())["body"]
        blob, = body["blobs"]
        correct = {k: blob[k] for k in ("blob_ref", "byte_length", "digest")}
        for change in (dict(blob_ref="blob:other"), dict(byte_length=20.0), dict(digest={})):
            with self.subTest(change=change):
                cli = Mock(side_effect=[{"data": body["content_roots"][0]},
                                        {"data": dict(correct, **change)}])
                with self.assertRaisesRegex(AssertionError, "Unexpected blob metadata"):
                    walkthrough.read_report(cli, "source.sqlite", body["version"], body, "read-v1.txt")

    def test_readback_and_copy_check_against_known_bytes(self):
        for label in ("v1", "v2"):
            data = (self.work / f"report-{label}.txt").read_bytes()
            for prefix in ("read", "copied"):
                (self.work / f"{prefix}-{label}.txt").write_bytes(data)
        self.run_example(self.read)
        self.run_example(self.copied)
        wrong = b"Quarterly report v9\n"
        (self.work / "read-v2.txt").write_bytes(wrong)
        (self.work / "copied-v2.txt").write_bytes(wrong)
        self.run_example(self.copied, "copied-v2.txt", ("-OO",))
        # The second report and its copy now agree with each other but are wrong.
        (self.work / "report-v2.txt").write_bytes(wrong)
        for flags in ((), ("-O",), ("-OO",)):
            with self.subTest(flags=flags):
                self.run_example(self.read, "Unexpected report bytes", flags)
                self.run_example(self.copied, "Unexpected report bytes", flags)
