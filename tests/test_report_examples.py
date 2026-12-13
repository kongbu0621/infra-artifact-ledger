"""Run the report guide's standalone checks, including optimized Python."""
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class ReportExamples(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        guide = (ROOT / "docs/USAGE.md").read_text(encoding="utf-8")
        report = (ROOT / "docs/REUSE_EXAMPLE.md").read_text(encoding="utf-8")
        cls.library = re.search(r"```python\n(.*?)\n```", guide, re.S)[1]
        cls.prepare, cls.read, cls.copied = re.findall(
            r'''"\$LEDGER_VENV/bin/python" - <<'PY'\n(.*?)\nPY\n''', report, re.S)
        cls.requests = dict(re.findall(
            r"保存为 `((?:create|append)-[^`]+\.json)`[^\n]*\n\n```json\n(.*?)\n```", report, re.S))

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.work = Path(folder.name)
        self.run_example(self.prepare)
        for name in ("create-report.json", "append-v1.json", "append-v2.json"):
            (self.work / name).write_text(self.requests[name], encoding="utf-8")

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
