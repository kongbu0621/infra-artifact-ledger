"""Run the published report tutorial against an isolated installed wheel.

Run using the consumer venv's Python with -I and without -O/-OO. This does not add
the repository's src directory to sys.path or implement any Ledger behavior.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile


# Public A1 compatibility markers from INTERFACE_PROFILE §2.1, independent of the exporter.
A1_HEADER = {
    "contract_version": "0.1.0", "contract_status": "candidate",
    "schema_id": "urn:code-driver-theory:artifact-ledger:v0.1:candidate",
    "theory_baseline": {"repository": "kongbu0621/code-driver-theory",
                        "commit": "9e2bc8217f05d5b604e24fa56dad2525f35983f1"},
}


def encoded(value):
    """Independent encoding for the report's fixed A1 JSON shapes."""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def cli_response(raw):
    # str.splitlines() treats legal characters within JSON strings as delimiters.
    result = json.loads(raw.decode("utf-8"))
    if raw != encoded(result) + b"\n":
        raise AssertionError("Expected one canonical UTF-8 JSON response with a final LF")
    return result


def check_ok(command, result):
    if (set(result) != {"status", "commit_state", "data"} or result["status"] != "OK"
            or result["commit_state"] != "not_applicable"):
        raise AssertionError(f"Unexpected {command} success response")
    if command == "init":
        expected = {"profile": "bounded-local-v0.1", "storage_schema_version": 1}
        if encoded(result["data"]) != encoded(expected):
            raise AssertionError("Unexpected Ledger profile or storage schema")


def check_summary(actual, *, imported=False):
    counts = dict(artifacts=1, versions=2, content_roots=2, blobs=2, manifests=0,
                  provenance_links=1, idempotency_records=4 if imported else 3,
                  import_receipts=1 if imported else 0)
    expected = dict(counts=counts, verified_byte_length=40, verified_blob_count=2)
    if encoded(actual) != encoded(expected):
        raise AssertionError("Unexpected report verification counts")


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


def report_history(ledger, artifact, bodies):
    """Build the expected history from the original requests and individually read records."""
    def read(kind, field, original):
        stored = ledger.get_record(kind, original[field])
        timestamp = stored.get("recorded_at")
        if not isinstance(timestamp, str) or not timestamp or stored != dict(original, recorded_at=timestamp):
            raise AssertionError(f"Stored {kind} differs from request: {original[field]}")
        return stored

    versions, links = [], []
    for body in bodies:
        versions.append(read("version", "version_id", body["version"]))
        links.extend(read("provenance_link", "provenance_id", link) for link in body["provenance_links"])
    expected = {
        "artifact": read("artifact", "artifact_id", artifact),
        "versions": sorted(versions, key=lambda v: v["version_id"]),
        "provenance_links": sorted(links, key=lambda link: link["provenance_id"]),
    }
    if ledger.get_history(artifact["artifact_id"]) != expected:
        raise AssertionError("Library history differs from the individual report records")
    return expected


def read_report(cli, database, version, body, output):
    """Follow the selected version in this database, checking the original append."""
    if any(version[key] != value for key, value in body["version"].items()):
        raise AssertionError(f"Unexpected report version in {database}")
    root = cli("get", "--db", database, "--kind", "content_root",
               "--id", version["content_root_ref"])["data"]
    if root["kind"] != "blob" or [root] != body["content_roots"]:
        raise AssertionError(f"Unexpected content root for {version['version_id']} in {database}")
    data = cli("read-blob", "--db", database, "--blob-ref", root["blob_ref"], "--output", output)["data"]
    blob, = body["blobs"]
    expected = {key: blob[key] for key in ("blob_ref", "byte_length", "digest")}
    if encoded(data) != encoded(expected):
        raise AssertionError(f"Unexpected blob metadata for {version['version_id']} in {database}")


def operation(ledger, request):
    return ledger.get_operation(request["idempotency_scope_ref"], request["operation_kind"],
                                request["idempotency_key"])


def check_write_receipt(result, request, replayed, saved):
    kind, body = request["operation_kind"], request["body"]
    if kind == "create_artifact":
        ref = body["artifact"]["artifact_id"]
    elif kind == "append_version":
        ref = body["version"]["version_id"]
    elif kind == "import_bundle":
        ref = body["import_receipt_id"]
    else:
        raise AssertionError(f"Unexpected operation: {kind}")
    timestamp = saved["recorded_at"]
    expected = {"status": "COMMITTED", "commit_state": "committed", "operation_kind": kind,
                "result_ref": ref, "recorded_at": timestamp, "replayed": replayed}
    # Dict equality alone treats integer 0/1 as False/True.
    if (not isinstance(timestamp, str) or not timestamp or saved["result_ref"] != ref or result != expected
            or result.get("replayed") is not replayed):
        raise AssertionError(f"Unexpected write response for {ref}")


def check_import_receipt(receipt, result, artifact_refs):
    """Use the checked write response and source IDs, even if both destination reads agree."""
    expected = dict(import_receipt_id=result["result_ref"], recorded_at=result["recorded_at"],
                    imported_artifact_refs=sorted(artifact_refs))
    if receipt != expected:
        raise AssertionError("Import receipt differs from the write response or source artifacts")


def check_operation(saved, request, bundle=None):
    identity = {key: request[key] for key in ("idempotency_scope_ref", "operation_kind", "idempotency_key")}
    semantic = {key: request[key] for key in ("contract_version", "idempotency_scope_ref", "operation_kind", "body")}
    if request["operation_kind"] == "import_bundle":
        if bundle is None:
            raise AssertionError("Original import metadata is required")
        semantic["body"] = dict(request["body"], bundle=bundle)
    fingerprint = {"algorithm": "sha256", "value": hashlib.sha256(encoded(semantic)).hexdigest()}
    if any(saved[k] != v for k, v in identity.items()) or saved["request_fingerprint"] != fingerprint:
        raise AssertionError("Operation identity or fingerprint differs from the submitted request")


def report_records(history, bodies, operations):
    """Expected export collections from the source reads and the two original appends."""
    def ordered(rows, *fields):
        return sorted(rows, key=lambda row: tuple(row[field] for field in fields))

    return dict(
        artifacts=[history["artifact"]], versions=history["versions"],
        provenance_links=history["provenance_links"], manifests=[], import_receipts=[],
        content_roots=ordered((b["content_roots"][0] for b in bodies.values()), "content_root_ref"),
        blobs=ordered((b["blobs"][0] for b in bodies.values()), "blob_ref"),
        idempotency_records=ordered((op["idempotency_record"] for op in operations.values()),
                                    "idempotency_scope_ref", "operation_kind", "idempotency_key"),
    )


def export_json(raw):
    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise AssertionError("Duplicate field in report export")
        return result

    def invalid_number(value):
        raise AssertionError(f"Expected integer JSON numbers in report export, got {value}")

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique,
                      parse_float=invalid_number, parse_constant=invalid_number)


def report_bundle(package, records, payloads):
    """Check this fixed report before init. An importer can accept other collection orders."""
    def content(raw):
        return dict(encoding="base64", data=base64.b64encode(raw).decode("ascii"), byte_length=len(raw),
                    digest=dict(algorithm="sha256", value=hashlib.sha256(raw).hexdigest()))

    transport = export_json(package)
    data = transport["metadata"]["data"]
    if not isinstance(data, str) or len(data) % 4:
        raise AssertionError("Invalid Base64 metadata")
    padding = 2 if data.endswith("==") else int(data.endswith("="))
    if len(data) // 4 * 3 - padding > 8 * 1024**2:
        raise AssertionError("Report metadata exceeds 8 MiB")
    metadata = base64.b64decode(data, validate=True)
    # The digest covers the actual metadata bytes, not a serialization of the parsed records.
    expected = dict(transport_version="0.1.0", profile="bounded-local-v0.1", metadata=content(metadata),
                    payloads=[dict(blob_ref=ref, **content(payloads[ref])) for ref in sorted(payloads)])
    if encoded(transport) != encoded(expected):
        raise AssertionError("Report transport differs from the metadata bytes or original payloads")
    bundle = export_json(metadata)
    if not isinstance(bundle, dict) or {k: v for k, v in bundle.items() if k not in records} != A1_HEADER:
        raise AssertionError("Unexpected report metadata header")
    for collection, rows in records.items():
        if encoded(bundle.get(collection)) != encoded(rows):
            raise AssertionError(f"Unexpected report export collection: {collection}")
    return bundle


def read_export(path, limit, error):
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        if size > limit:
            raise AssertionError(error)
        # Bound the read even if the file grows after fstat.
        raw = stream.read(size + 1)
        if len(raw) != size:
            raise AssertionError(f"Export size changed while reading {path.name}")
        return raw


def transfer_report(cli, work, request, records, payloads):
    package_path = work / "report-package.json"
    descriptor_path = work / "report-package-descriptor.json"
    request_path = work / "import-report.json"
    files = ("--package", package_path.name, "--descriptor", descriptor_path.name)
    exported = cli("export", "--db", "source.sqlite", *files)
    descriptor = read_export(descriptor_path, 4096, "Saved descriptor exceeds 4 KiB")
    package = read_export(package_path, 384 * 1024**2, "Report package exceeds 384 MiB")
    # The descriptor covers the exact file, including any JSON whitespace.
    expected = {"transport_version": "0.1.0", "package_byte_length": len(package),
                "package_digest": {"algorithm": "sha256", "value": hashlib.sha256(package).hexdigest()}}
    if encoded(exported["data"]) != encoded({"descriptor": expected}):
        raise AssertionError("Export response differs from the package bytes")
    if encoded(export_json(descriptor)) != encoded(expected):
        raise AssertionError("Saved descriptor differs from the package bytes")
    bundle = report_bundle(package, records, payloads)

    # The semantic fingerprint alone cannot prove the same files were replayed.
    originals = {request_path: request, package_path: package, descriptor_path: descriptor}

    def check_inputs():
        for path, raw in originals.items():
            with path.open("rb") as stream:
                view = memoryview(raw)
                chunk = 1024**2
                for offset in range(0, len(view), chunk):
                    expected_part = view[offset:offset + chunk]
                    if stream.read(len(expected_part)) != expected_part:
                        raise AssertionError(f"Import input changed: {path.name}")
                if stream.read(1):
                    raise AssertionError(f"Import input changed: {path.name}")

    check_inputs()
    cli("init", "--db", "destination.sqlite")
    args = ("write", "--db", "destination.sqlite", "--request", request_path.name, *files)
    check_inputs()
    receipt = cli(*args, bundle=bundle)
    check_inputs()
    replay = cli(*args, replayed=True, bundle=bundle)
    check_inputs()
    if replay != dict(receipt, replayed=True):
        raise AssertionError("Import replay differs from the original receipt")
    return receipt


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
        operations = {}
        reports = {n: f"Quarterly report v{n}\n".encode() for n in (1, 2)}
        for number, data in reports.items():
            (work / f"report-v{number}.txt").write_bytes(data)

        def cli(*argv: str, expected: int = 0, replayed: bool = False, bundle=None) -> dict:
            # -I on the parent does not sanitize the child's environment.
            result = subprocess.run([sys.executable, "-I", str(executable), *argv], cwd=work,
                                    capture_output=True, check=False)
            assert result.returncode == expected, (argv, result.returncode, result.stdout, result.stderr)
            output = cli_response(result.stdout)
            if expected:
                assert output["status"] == "ERROR" and output["commit_state"] == "not_committed"
            elif argv[0] == "write":
                request_file = argv[argv.index("--request") + 1]
                request = json.loads(inputs[request_file])
                with library.open(work / argv[argv.index("--db") + 1]) as ledger:
                    recorded = operation(ledger, request)
                saved = recorded["idempotency_record"]
                check_write_receipt(output, request, replayed, saved)
                check_operation(saved, request, bundle)
                if request["operation_kind"] == "import_bundle":
                    refs = [a["artifact_id"] for a in bundle["artifacts"]]
                    check_import_receipt(recorded["result"], output, refs)
                if replayed:
                    assert recorded == operations[request_file]
                else:
                    operations[request_file] = recorded
            else:
                check_ok(argv[0], output)
            calls.append({"argv": list(argv), "exit": result.returncode, "status": output["status"]})
            return output

        cli("init", "--db", "source.sqlite")
        cli("write", "--db", "source.sqlite", "--request", "create-report.json")
        for number in (1, 2):
            response = cli("write", "--db", "source.sqlite", "--request", f"append-v{number}.json",
                           "--payload-map", f"payload-v{number}.json")
        original = response
        artifact = json.loads(inputs["create-report.json"])["body"]["artifact"]
        artifact_id = artifact["artifact_id"]
        bodies = {n: json.loads(inputs[f"append-v{n}.json"])["body"] for n in reports}
        with library.open(work / "source.sqlite") as ledger:
            history = report_history(ledger, artifact, bodies.values())
        assert operations["create-report.json"]["result"] == history["artifact"]
        versions = {v["version_id"]: v for v in history["versions"]}
        for number, body in bodies.items():
            version_id = body["version"]["version_id"]
            version = cli("get", "--db", "source.sqlite", "--kind", "version",
                          "--id", version_id)["data"]
            assert version == versions[version_id] == operations[f"append-v{number}.json"]["result"], version_id
            output = f"read-v{number}.txt"
            read_report(cli, "source.sqlite", version, body, output)
            assert (work / output).read_bytes() == reports[number]
        source_history = cli("history", "--db", "source.sqlite", "--artifact-id", artifact_id)["data"]
        assert source_history == history, "Source CLI history differs from the original report records"
        source = cli("verify", "--db", "source.sqlite")["data"]
        check_summary(source)
        replay = cli("write", "--db", "source.sqlite", "--request", "append-v2.json",
                     "--payload-map", "payload-v2.json", replayed=True)
        assert replay == dict(original, replayed=True)
        conflict = json.loads(inputs["create-report.json"])
        conflict["body"]["artifact"]["type_ref"]["type_version"] = "2"
        (work / "create-report-conflict.json").write_text(json.dumps(conflict), encoding="utf-8")
        rejected = cli("write", "--db", "source.sqlite", "--request", "create-report-conflict.json", expected=4)
        assert rejected["code"] == "IDEMPOTENCY_CONFLICT"
        query = cli("operation", "--db", "source.sqlite", "--request", "query-v2.json")["data"]
        assert query == operations["append-v2.json"]
        records = report_records(history, bodies, operations)
        payloads = {body["blobs"][0]["blob_ref"]: reports[n] for n, body in bodies.items()}
        receipt = transfer_report(cli, work, inputs["import-report.json"], records, payloads)
        copied = cli("history", "--db", "destination.sqlite", "--artifact-id", artifact_id)["data"]
        assert copied == history, "Imported CLI history differs from the original report records"
        assert cli("operation", "--db", "destination.sqlite", "--request", "query-v2.json")["data"] == query
        with library.open(work / "destination.sqlite") as ledger:
            assert report_history(ledger, artifact, bodies.values()) == history
            for name, recorded in operations.items():
                assert operation(ledger, json.loads(inputs[name])) == recorded
        imported = cli("get", "--db", "destination.sqlite", "--kind", "import_receipt", "--id", receipt["result_ref"])["data"]
        check_import_receipt(imported, receipt, [artifact_id])
        versions = {v["version_id"]: v for v in copied["versions"]}
        for number, body in bodies.items():
            output = f"copied-v{number}.txt"
            version = versions[body["version"]["version_id"]]
            read_report(cli, "destination.sqlite", version, body, output)
            assert (work / output).read_bytes() == reports[number]
            assert (work / f"report-v{number}.txt").read_bytes() == reports[number]
        target = cli("verify", "--db", "destination.sqlite")["data"]
        check_summary(target, imported=True)
        # Run the actual library snippet from USAGE, in its separate database.
        usage = (repo / "docs/USAGE.md").read_text(encoding="utf-8")
        snippet = re.search(r"```python\n(.*?)\n```", usage, re.S)[1]
        script = work / "library_consumer.py"
        script.write_text(snippet, encoding="utf-8")
        run = subprocess.run([sys.executable, "-I", str(script)], cwd=work,
                             capture_output=True, text=True, check=False)
        assert run.returncode == 0, (run.stdout, run.stderr)
        with library.open(work / "python-source.sqlite") as ledger:
            check_summary(ledger.verify())
        print(json.dumps({"result": "PASS", "python": sys.version.split()[0],
                          "sqlite": sqlite3.sqlite_version,
                          "package_version": importlib.metadata.version("infra-artifact-ledger"),
                          "module_path": str(module_path), "cli_calls": calls,
                          "library_guide": "PASS", "source_counts": source["counts"],
                          "target_counts": target["counts"], "verified_bytes": 40}, ensure_ascii=False))


if __name__ == "__main__":
    main()
