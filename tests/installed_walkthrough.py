"""Run the published report tutorial against an isolated installed wheel.

Run using the consumer venv's Python with -I and without -O/-OO. This does not add
the repository's src directory to sys.path or implement any Ledger behavior.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile


def write_report_inputs(report: Path, work: Path) -> dict[str, bytes]:
    """Pass the published JSON to the consumer without parsing or reformatting it."""
    text = report.read_bytes().decode("utf-8")
    pattern = r"保存为 `([^`\r\n]+\.json)`[^\r\n]*\r?\n\r?\n```json\r?\n(.*?)\r?\n```(?=\r?\n|$)"
    inputs = {}
    for name, block in re.findall(pattern, text, re.S):
        if name in inputs:
            raise ValueError(f"Duplicate report input: {name}")
        inputs[name] = block.encode("utf-8")
    required = {"create-report.json", "append-v1.json", "append-v2.json",
                "payload-v1.json", "payload-v2.json", "query-v2.json", "import-report.json"}
    if set(inputs) != required:
        raise ValueError(f"Missing or unexpected report inputs: {sorted(set(inputs) ^ required)}")
    for name, data in inputs.items():
        (work / name).write_bytes(data)
    return inputs


def read_report(cli, database, version, body, output):
    """Follow the selected version in this database, checking the original append."""
    if any(version[key] != value for key, value in body["version"].items()):
        raise AssertionError(f"Unexpected report version in {database}")
    root = cli("get", "--db", database, "--kind", "content_root",
               "--id", version["content_root_ref"])["data"]
    if root["kind"] != "blob" or [root] != body["content_roots"]:
        raise AssertionError(f"Unexpected content root for {version['version_id']} in {database}")
    cli("read-blob", "--db", database, "--blob-ref", root["blob_ref"], "--output", output)


def check_write_receipt(result, request, replayed):
    kind, body = request["operation_kind"], request["body"]
    if kind == "create_artifact":
        ref = body["artifact"]["artifact_id"]
    elif kind == "append_version":
        ref = body["version"]["version_id"]
    elif kind == "import_bundle":
        ref = body["import_receipt_id"]
    else:
        raise AssertionError(f"Unexpected operation: {kind}")
    timestamp = result.get("recorded_at")
    expected = {"status": "COMMITTED", "commit_state": "committed", "operation_kind": kind,
                "result_ref": ref, "recorded_at": timestamp, "replayed": replayed}
    # Dict equality alone treats integer 0/1 as False/True.
    if (not isinstance(timestamp, str) or not timestamp or result != expected
            or result.get("replayed") is not replayed):
        raise AssertionError(f"Unexpected write response for {ref}")


def main() -> None:
    # Some assertions execute CLI operations. Refuse optimization before fixture work.
    if not __debug__:
        raise SystemExit("Installed walkthrough requires assertions; remove -O/-OO.")
    if not sys.flags.isolated or sys.prefix == sys.base_prefix:
        raise SystemExit("Use the consumer virtual environment's Python with -I.")
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    args = parser.parse_args()
    repo = args.repo.resolve()
    import infra_artifact_ledger as library

    module_path = Path(library.__file__).resolve()
    assert repo not in module_path.parents, module_path
    assert Path(sys.prefix).resolve() in module_path.parents, module_path
    executable = Path(sys.executable).parent / "artifact-ledger"
    calls = []
    with tempfile.TemporaryDirectory(prefix="ledger-installed-consumer-") as temp:
        work = Path(temp)
        inputs = write_report_inputs(repo / "docs/REUSE_EXAMPLE.md", work)
        reports = {n: f"Quarterly report v{n}\n".encode() for n in (1, 2)}
        for number, data in reports.items():
            (work / f"report-v{number}.txt").write_bytes(data)

        def cli(*argv: str, expected: int = 0, replayed: bool = False) -> dict:
            # -I on the parent does not sanitize the child's environment.
            result = subprocess.run([sys.executable, "-I", str(executable), *argv], cwd=work,
                                    capture_output=True, text=True, check=False)
            assert result.returncode == expected, (argv, result.returncode, result.stdout, result.stderr)
            assert result.stdout.endswith("\n") and len(result.stdout.splitlines()) == 1, result.stdout
            output = json.loads(result.stdout)
            if expected:
                assert output["status"] == "ERROR" and output["commit_state"] == "not_committed"
            elif argv[0] == "write":
                request_file = argv[argv.index("--request") + 1]
                check_write_receipt(output, json.loads(inputs[request_file]), replayed)
            else:
                assert output["status"] == "OK" and output["commit_state"] == "not_applicable"
            calls.append({"argv": list(argv), "exit": result.returncode, "status": output["status"]})
            return output

        cli("init", "--db", "source.sqlite")
        cli("write", "--db", "source.sqlite", "--request", "create-report.json")
        for number in (1, 2):
            response = cli("write", "--db", "source.sqlite", "--request", f"append-v{number}.json",
                           "--payload-map", f"payload-v{number}.json")
        original = response
        bodies = {n: json.loads(inputs[f"append-v{n}.json"])["body"] for n in reports}
        for number, body in bodies.items():
            version = cli("get", "--db", "source.sqlite", "--kind", "version",
                          "--id", body["version"]["version_id"])["data"]
            output = f"read-v{number}.txt"
            read_report(cli, "source.sqlite", version, body, output)
            assert (work / output).read_bytes() == reports[number]
        history = cli("history", "--db", "source.sqlite", "--artifact-id", "artifact:quarterly-001")["data"]
        source = cli("verify", "--db", "source.sqlite")["data"]
        assert source["counts"] == dict(artifacts=1, versions=2, content_roots=2, blobs=2,
                                       manifests=0, provenance_links=1, idempotency_records=3, import_receipts=0)
        assert source["verified_byte_length"] == 40 and source["verified_blob_count"] == 2
        replay = cli("write", "--db", "source.sqlite", "--request", "append-v2.json",
                     "--payload-map", "payload-v2.json", replayed=True)
        assert replay == dict(original, replayed=True)
        conflict = json.loads(inputs["create-report.json"])
        conflict["body"]["artifact"]["type_ref"]["type_version"] = "2"
        (work / "conflict.json").write_text(json.dumps(conflict), encoding="utf-8")
        rejected = cli("write", "--db", "source.sqlite", "--request", "conflict.json", expected=4)
        assert rejected["code"] == "IDEMPOTENCY_CONFLICT"
        query = cli("operation", "--db", "source.sqlite", "--request", "query-v2.json")["data"]
        request = json.loads(inputs["append-v2.json"])
        semantic = {key: request[key] for key in ("contract_version", "idempotency_scope_ref", "operation_kind", "body")}
        digest = hashlib.sha256(json.dumps(semantic, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()
        saved = query["idempotency_record"]
        assert saved["request_fingerprint"] == {"algorithm": "sha256", "value": digest}
        assert saved["result_ref"] == original["result_ref"] and saved["recorded_at"] == original["recorded_at"]
        cli("export", "--db", "source.sqlite", "--package", "package.json", "--descriptor", "descriptor.json")
        cli("init", "--db", "destination.sqlite")
        import_args = ("write", "--db", "destination.sqlite", "--request", "import-report.json",
                       "--package", "package.json", "--descriptor", "descriptor.json")
        receipt = cli(*import_args)
        assert cli(*import_args, replayed=True) == dict(receipt, replayed=True)
        copied = cli("history", "--db", "destination.sqlite", "--artifact-id", "artifact:quarterly-001")["data"]
        assert copied == history
        assert cli("operation", "--db", "destination.sqlite", "--request", "query-v2.json")["data"] == query
        imported = cli("get", "--db", "destination.sqlite", "--kind", "import_receipt", "--id", receipt["result_ref"])["data"]
        assert imported["imported_artifact_refs"] == ["artifact:quarterly-001"]
        versions = {v["version_id"]: v for v in copied["versions"]}
        for number, body in bodies.items():
            output = f"copied-v{number}.txt"
            version = versions[body["version"]["version_id"]]
            read_report(cli, "destination.sqlite", version, body, output)
            assert (work / output).read_bytes() == reports[number]
            assert (work / f"report-v{number}.txt").read_bytes() == reports[number]
        target = cli("verify", "--db", "destination.sqlite")["data"]
        assert target["counts"] == dict(source["counts"], idempotency_records=4, import_receipts=1)
        assert target["verified_byte_length"] == 40 and target["verified_blob_count"] == 2
        # Run the actual library snippet from USAGE, in its separate database.
        usage = (repo / "docs/USAGE.md").read_text(encoding="utf-8")
        snippet = re.search(r"```python\n(.*?)\n```", usage, re.S)[1]
        script = work / "library_consumer.py"
        script.write_text(snippet, encoding="utf-8")
        run = subprocess.run([sys.executable, "-I", str(script)], cwd=work,
                             capture_output=True, text=True, check=False)
        assert run.returncode == 0, (run.stdout, run.stderr)
        with library.open(work / "python-source.sqlite") as ledger:
            assert ledger.verify() == source
        print(json.dumps({"result": "PASS", "python": sys.version.split()[0],
                          "sqlite": sqlite3.sqlite_version,
                          "package_version": importlib.metadata.version("infra-artifact-ledger"),
                          "module_path": str(module_path), "cli_calls": calls,
                          "library_guide": "PASS", "source_counts": source["counts"],
                          "target_counts": target["counts"], "verified_bytes": 40}, ensure_ascii=False))


if __name__ == "__main__":
    main()
