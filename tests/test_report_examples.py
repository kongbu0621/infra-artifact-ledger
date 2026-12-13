"""Run the report guide's standalone checks, including optimized Python."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock

if __package__:
    from .installed_walkthrough import check_write_receipt, read_report, write_report_inputs
else:
    from installed_walkthrough import check_write_receipt, read_report, write_report_inputs


ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs/REUSE_EXAMPLE.md"


class ReportInputs(unittest.TestCase):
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
                write_report_inputs(report, work)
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
                    write_report_inputs(report, work)
                self.assertEqual(list(work.iterdir()), [report])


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
        write_report_inputs(REPORT, self.work)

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

    def test_provenance_with_correct_counts_but_wrong_relation(self):
        second = self.work / "append-v2.json"
        request = json.loads(second.read_bytes())
        request["body"]["provenance_links"][0]["relation_ref"]["namespace"] = "other"
        second.write_text(json.dumps(request), encoding="utf-8")
        self.run_example(self.library, "Expected v2 to be derived from v1", ("-OO",))

    def test_optimized_library_example(self):
        self.run_example(self.library, flags=("-OO",))
        self.assertTrue((self.work / "python-source.sqlite").is_file())

    def test_cli_first_write_and_replay_require_exact_receipts(self):
        request = json.loads((self.work / "import-report.json").read_bytes())
        for replayed in (False, True):
            result = dict(status="COMMITTED", commit_state="committed", operation_kind="import_bundle",
                          result_ref=request["body"]["import_receipt_id"],
                          recorded_at="2026-09-20T00:00:00Z", replayed=replayed)
            check_write_receipt(result, request, replayed)
            for change in (dict(replayed=int(replayed)), dict(replayed=not replayed),
                           dict(commit_state="unknown"), dict(recorded_at=None), dict(result_ref="other")):
                with self.subTest(replayed=replayed, change=change):
                    with self.assertRaisesRegex(AssertionError, "Unexpected write response"):
                        check_write_receipt(dict(result, **change), request, replayed)

    def test_destination_root_points_to_the_other_report(self):
        first, second = (json.loads((self.work / f"append-v{n}.json").read_bytes())["body"]
                         for n in (1, 2))
        version = first["version"]
        other = second["content_roots"][0]["blob_ref"]
        root = dict(first["content_roots"][0], blob_ref=other)
        cli = Mock(return_value={"data": root})
        with self.assertRaisesRegex(AssertionError, "Unexpected content root"):
            read_report(cli, "destination.sqlite", version, first, "copied-v1.txt")
        cli.assert_called_once_with("get", "--db", "destination.sqlite", "--kind", "content_root",
                                    "--id", version["content_root_ref"])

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
