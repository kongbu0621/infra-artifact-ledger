# 独立复用示例：普通报告的版本归档与搬运

状态：**源于 A1 `0.1.0a1` alpha 的可执行合成报告教程，基本读写接口继续适用于 `0.2.0a1`**。A1 主流程已通过隔离安装的 CLI walkthrough，并运行对应 Python 库代码块；历史源提交、wheel 和执行结果见 [验证记录](A1_VALIDATION.md)。当前版本安装入口见[安装指南](INSTALL.md)，字段和错误以 [公共接口](INTERFACE_PROFILE.md) 为准；本例不覆盖 [实施计划](IMPLEMENTATION_PLAN.md) P1–P5 的全部验收。

场景：一个普通报告管理程序要保存季度报告 v1、v2，明确 v2 来自 v1，随后将完整历史搬到另一新 Ledger。它不需要 Code Driver、Agent、模型账号或私有仓库。报告审批、展示名称和“当前采用哪个版本”由报告程序负责；Ledger 只保存精确身份、版本、内容与来源关系。

## 1. 安装与准备

先按[安装指南](INSTALL.md)使用固定源码构建并安装 `0.2.0a1` wheel；已经完成安装的读者直接复用同一环境。当前没有 PyPI 发布，不执行 `pip install infra-artifact-ledger` 猜测包来源。本示例在已验证的 Linux 环境运行；安装完成后，从一个全新、本地可靠文件系统目录开始，所有数据库和输出目标必须不存在。

主流程中每条命令都须退出 0、响应及内容符合本节预期后再继续；任何非预期失败都停止并按错误语义核对。准备代码会开启遇错停止，创建或进入目录失败时不再执行后续写入。§6 的冲突反例单独预期退出 4，不混同主流程成功。以下 Python 片段仅生成合成输入和独立核对输出，不实现 Ledger。`LEDGER_VENV` 必须改为安装指南中已安装 wheel 的同一个 runtime venv 的绝对路径，保留引号以支持路径中的空格；本例显式使用该环境，不依赖激活：

```sh
set -eu
LEDGER_VENV='/path/to/venvs/report-tool'
mkdir ledger-report-demo
cd ledger-report-demo
"$LEDGER_VENV/bin/python" - <<'PY'
from pathlib import Path
for name, data in [("report-v1.txt", b"Quarterly report v1\n"),
                   ("report-v2.txt", b"Quarterly report v2\n")]:
    with Path(name).open("xb") as stream:
        stream.write(data)
PY
"$LEDGER_VENV/bin/artifact-ledger" init --db source.sqlite
```

两次建库（此处的源库和 §7 的目标库）都要核对 `init` 的 `data`。预期为 `{"profile":"bounded-local-v0.1","storage_schema_version":1}`。这里的整数 1 是本地存储格式版本，交换文件的传输版本另行核对。

这两个报告文件均为精确 UTF-8/ASCII，末尾只有一个 LF，无 BOM。不要用编辑器将 LF 改为 CRLF。下表摘要已独立计算，并在产品实际写入、指定版本读回和导入后逐字节比较；具体执行记录见验证记录。

| 文件 | 原始字节长度 | SHA-256 |
|---|---:|---|
| `report-v1.txt` | 20 | `8265a0f41e6eedc0cca8eac41aafdf58cb1c3a13c7e85c70fe2cf22afecd70cc` |
| `report-v2.txt` | 20 | `e9e325ce5cc05f1a9472d39515a371f68294c50bb726a5f07e8910a52754b927` |

下列 JSON 分别按标注文件名保存到该目录，使用 UTF-8、无 BOM。它们没有注释、省略号或占位摘要。所有 owned ID 跨类型唯一；文件名只是 CLI 输入位置。应用须保留请求、幂等三元组和输入字节用于核对或重试，不自行填入新 `recorded_at`。

## 2. 创建报告身份

保存为 `create-report.json`：

```json
{
  "profile": "bounded-local-v0.1",
  "contract_version": "0.1.0",
  "operation_kind": "create_artifact",
  "idempotency_scope_ref": "demo:reports",
  "idempotency_key": "create-quarterly-001",
  "body": {
    "artifact": {
      "artifact_id": "artifact:quarterly-001",
      "namespace_ref": "demo:reports",
      "type_ref": {"namespace": "demo", "type_id": "report", "type_version": "1"}
    }
  }
}
```

```sh
"$LEDGER_VENV/bin/artifact-ledger" write --db source.sqlite --request create-report.json
```

预期退出 0，`status=COMMITTED`、`commit_state=committed`、`operation_kind=create_artifact`、`result_ref=artifact:quarterly-001`、`replayed=false`，以及本次服务端生成的 `recorded_at`。此刻只有报告身份，尚无内容或版本。

## 3. 登记 v1 和实际内容

保存为 `append-v1.json`：

```json
{
  "profile": "bounded-local-v0.1",
  "contract_version": "0.1.0",
  "operation_kind": "append_version",
  "idempotency_scope_ref": "demo:reports",
  "idempotency_key": "append-quarterly-v1",
  "body": {
    "version": {
      "version_id": "version:quarterly-001-v1",
      "artifact_id": "artifact:quarterly-001",
      "content_root_ref": "root:quarterly-001-v1",
      "parent_version_refs": [],
      "external_source_refs": [],
      "capture_refs": [],
      "handling_policy_refs": []
    },
    "content_roots": [{"content_root_ref": "root:quarterly-001-v1", "kind": "blob", "blob_ref": "blob:quarterly-001-v1"}],
    "blobs": [{"blob_ref": "blob:quarterly-001-v1", "digest": {"algorithm": "sha256", "value": "8265a0f41e6eedc0cca8eac41aafdf58cb1c3a13c7e85c70fe2cf22afecd70cc"}, "byte_length": 20, "payload_availability": "available"}],
    "manifests": [],
    "provenance_links": []
  }
}
```

保存为 `payload-v1.json`：

```json
[{"blob_ref": "blob:quarterly-001-v1", "input_path": "report-v1.txt"}]
```

```sh
"$LEDGER_VENV/bin/artifact-ledger" write --db source.sqlite --request append-v1.json --payload-map payload-v1.json
```

预期 `COMMITTED`，`result_ref=version:quarterly-001-v1`，`replayed=false`。CLI 必须读取真实文件并校验长度和摘要；仅保存 Blob metadata 不构成本步骤成功。

## 4. 登记 v2、父关系与来源关系

保存为 `append-v2.json`：

```json
{
  "profile": "bounded-local-v0.1",
  "contract_version": "0.1.0",
  "operation_kind": "append_version",
  "idempotency_scope_ref": "demo:reports",
  "idempotency_key": "append-quarterly-v2",
  "body": {
    "version": {
      "version_id": "version:quarterly-001-v2",
      "artifact_id": "artifact:quarterly-001",
      "content_root_ref": "root:quarterly-001-v2",
      "parent_version_refs": ["version:quarterly-001-v1"],
      "external_source_refs": [],
      "capture_refs": [],
      "handling_policy_refs": []
    },
    "content_roots": [{"content_root_ref": "root:quarterly-001-v2", "kind": "blob", "blob_ref": "blob:quarterly-001-v2"}],
    "blobs": [{"blob_ref": "blob:quarterly-001-v2", "digest": {"algorithm": "sha256", "value": "e9e325ce5cc05f1a9472d39515a371f68294c50bb726a5f07e8910a52754b927"}, "byte_length": 20, "payload_availability": "available"}],
    "manifests": [],
    "provenance_links": [{
      "provenance_id": "provenance:quarterly-v2-from-v1",
      "subject_version_ref": "version:quarterly-001-v2",
      "relation_ref": {"namespace": "demo", "relation_id": "derived_from", "relation_version": "1"},
      "object": {"kind": "artifact_version", "ref": "version:quarterly-001-v1"}
    }]
  }
}
```

保存为 `payload-v2.json`：

```json
[{"blob_ref": "blob:quarterly-001-v2", "input_path": "report-v2.txt"}]
```

```sh
"$LEDGER_VENV/bin/artifact-ledger" write --db source.sqlite --request append-v2.json --payload-map payload-v2.json
```

预期 `COMMITTED`，`result_ref=version:quarterly-001-v2`，`replayed=false`。父关系表达版本演进，ProvenanceLink 表达调用方声明的来源；二者分别保存。这里不证明报告内容真实，也不自动把 v2 设为当前采用版本。

## 5. 精确读取与内容核对

```sh
"$LEDGER_VENV/bin/artifact-ledger" get --db source.sqlite --kind version --id version:quarterly-001-v1
"$LEDGER_VENV/bin/artifact-ledger" get --db source.sqlite --kind content_root --id root:quarterly-001-v1
"$LEDGER_VENV/bin/artifact-ledger" get --db source.sqlite --kind version --id version:quarterly-001-v2
"$LEDGER_VENV/bin/artifact-ledger" get --db source.sqlite --kind content_root --id root:quarterly-001-v2
"$LEDGER_VENV/bin/artifact-ledger" history --db source.sqlite --artifact-id artifact:quarterly-001
"$LEDGER_VENV/bin/artifact-ledger" read-blob --db source.sqlite --blob-ref blob:quarterly-001-v1 --output read-v1.txt
"$LEDGER_VENV/bin/artifact-ledger" read-blob --db source.sqlite --blob-ref blob:quarterly-001-v2 --output read-v2.txt
"$LEDGER_VENV/bin/artifact-ledger" verify --db source.sqlite
```

应用从所选 Version 返回的 `content_root_ref` 找 ContentRoot，再按其中的 `blob_ref` 取 bytes；本例命令显式列出预期引用，实际使用不可按 ID 前缀或命名习惯猜测。`get` 只读取记录，不能替代 `read-blob`/`verify` 的内容校验。重跑读取时给 `--output` 换一个尚不存在的路径；已有输出不能覆盖。后面的 export 两个输出同样必须使用新路径。

```sh
"$LEDGER_VENV/bin/python" - <<'PY'
from hashlib import sha256
from pathlib import Path
for name, expected in [("read-v1.txt", b"Quarterly report v1\n"),
                       ("read-v2.txt", b"Quarterly report v2\n")]:
    actual = Path(name).read_bytes()
    if actual != expected:
        raise SystemExit(f"Unexpected report bytes in {name}")
    print(name, len(actual), sha256(actual).hexdigest())
PY
```

预期实际 bytes 与原始输入逐字节一致，长度和摘要符合上表。不同 CLI 命令是不同进程，后续读取也应在前一进程退出后成功；这不是断电或 NAS 恢复验证。源库预期有 1 Artifact、2 Version、2 ContentRoot、2 Blob、0 Manifest、1 ProvenanceLink、3 成功幂等记录、0 ImportReceipt；`verified_blob_count=2`、`verified_byte_length=40`。

## 6. 重试、冲突与未知提交结果

原样再次执行 `append-v2.json` 及其 payload-map，预期返回原 `result_ref` 和原 `recorded_at`，`replayed=true`，上述记录数不变。不得重新生成 key 或改 ID 来“重试”。

冲突反例：复制 `create-report.json` 为 `create-report-conflict.json`，只将 `body.artifact.type_ref.type_version` 改为 `"2"`，其余字段特别是幂等三元组保持原值。单独执行以下命令，**预期退出 4**、`IDEMPOTENCY_CONFLICT`、`commit_state=not_committed`；原报告身份和历史不变。这是被拒绝输入的预期结果，不是主流程成功退出。下面显式核对退出码，使启用 `set -e` 的 Shell 也能在该预期反例后继续；若最后的 `test` 失败，先核对实际返回，再继续后续步骤。

```sh
LEDGER_CONFLICT_EXIT=0
"$LEDGER_VENV/bin/artifact-ledger" write --db source.sqlite --request create-report-conflict.json || LEDGER_CONFLICT_EXIT=$?
test "$LEDGER_CONFLICT_EXIT" -eq 4
```

无论是否发生响应丢失，都将以下查询保存为 `query-v2.json` 并执行，验证已经提交的 v2 可按原幂等身份找回；§7 也会复用此文件：

```json
{
  "idempotency_scope_ref": "demo:reports",
  "operation_kind": "append_version",
  "idempotency_key": "append-quarterly-v2"
}
```

```sh
"$LEDGER_VENV/bin/artifact-ledger" operation --db source.sqlite --request query-v2.json
```

正常流程预期退出 0，查询返回原幂等记录和完整 v2 记录；核对 `data.idempotency_record.result_ref` 与原结果，并按接口 §6 的规则重算原请求的语义指纹，与 `data.idempotency_record.request_fingerprint` 比较。

该查询只确认历史成功记录和 metadata，不重新证明报告 bytes 完整。需要消费报告时仍执行 §5 的 read-blob 与内容比较；若提交后仅 bytes 损坏，查询到原成功与内容校验失败可以同时成立。

附加故障场景：若 v2 写入响应丢失或收到 `DURABILITY_UNKNOWN`，仍用同一查询核对。`NOT_FOUND` 不证明尚在运行的旧调用永不提交；旧执行停止、连接恢复后再核对，或保留原三元组和原请求重试。`BUSY/not_committed` 可按原请求稍后重试；已确认 `committed` 的响应处理错误不能当作回滚。非零退出、断线或没有 JSON 都不能单独证明未提交。

## 7. 完整导出，再导入新的 Ledger

```sh
"$LEDGER_VENV/bin/artifact-ledger" export --db source.sqlite --package report-package.json --descriptor report-package-descriptor.json
```

完整 package 包含全部历史、原时间、成功幂等记录和两个 Blob 的 bytes。另一个文件是独立的 descriptor。先限制读取量，descriptor 最多 4 KiB，package 最多 384 MiB。解码 metadata 前，按 Base64 长度和末尾填充计算解码后的字节数，超过 8 MiB 就停止。建目标库前，按[接口 §7](INTERFACE_PROFILE.md#7-完整字节包与导出)核对以下内容。

1. `export` 响应的 `data` 只含 `descriptor`，其值与 `report-package-descriptor.json` 解析出的对象一致，传输版本为 `0.1.0`。
2. 对 `report-package.json` 的完整原始字节（包括空白）计算字节数和 SHA-256，分别与 `package_byte_length` 和 `package_digest` 核对。重新序列化 JSON 会改变核验对象。即使响应和描述文件一致，也要独立核对包本身。
3. 按严格 UTF-8 JSON 读取 descriptor、package 和解码后的 metadata，拒绝重复字段。核对 metadata 原始字节的长度和摘要，按[接口 §2.1](INTERFACE_PROFILE.md#21-portable-metadata-顶层)核对四个固定字段，再按源库记录核对各集合。导出时记录集合按各自标识升序排列，幂等记录按作用域、操作种类和键排序。本例导出时尚无历史导入回执，仍须写出 `"import_receipts":[]`。
4. `payloads` 按 BlobRef 升序排列。核对两项各自的引用、Base64 编码、实际长度和摘要，并与 §1 的原始报告逐字节比较。

首次导入可以接受集合次序不同或省略空回执集合的合法输入。只看导入成功会漏掉导出时的这些偏差。改变 metadata 的数组顺序或省略字段会改变导入指纹，重放仍须保留原输入。JSON 排版可以不同，各项长度与摘要按对应的实际字节核对。

保留这两份原始文件，不能用 SQLite 文件代替 package。缺件、任何摘要或长度不符、整库超过 profile 限额时均停止。来源需另行确认。将下方请求保存为 `import-report.json`。

```json
{
  "profile": "bounded-local-v0.1",
  "contract_version": "0.1.0",
  "operation_kind": "import_bundle",
  "idempotency_scope_ref": "demo:report-copy",
  "idempotency_key": "import-quarterly-001",
  "body": {"import_receipt_id": "receipt:quarterly-copy-001"}
}
```

确认导入请求和两个导出文件与留存的输入一致，再创建目标库并导入。

```sh
"$LEDGER_VENV/bin/artifact-ledger" init --db destination.sqlite
"$LEDGER_VENV/bin/artifact-ledger" write --db destination.sqlite --request import-report.json --package report-package.json --descriptor report-package-descriptor.json
"$LEDGER_VENV/bin/artifact-ledger" history --db destination.sqlite --artifact-id artifact:quarterly-001
"$LEDGER_VENV/bin/artifact-ledger" get --db destination.sqlite --kind import_receipt --id receipt:quarterly-copy-001
"$LEDGER_VENV/bin/artifact-ledger" operation --db destination.sqlite --request query-v2.json
"$LEDGER_VENV/bin/artifact-ledger" get --db destination.sqlite --kind content_root --id root:quarterly-001-v1
"$LEDGER_VENV/bin/artifact-ledger" get --db destination.sqlite --kind content_root --id root:quarterly-001-v2
```

读文件前先核对目标库的引用。按 `history` 中的 Version ID 找到各自的 `content_root_ref`，再把两次 `get` 返回的内容根逐一与原 append 请求比较。只有标识、`kind` 和 `blob_ref` 都相符，才用相应的 BlobRef 读取。命令中列出的是本例的预期值。若两个内容根交换了指向，版本历史和按已知 BlobRef 取得的文件仍可能完全相同，按版本取回的报告却会颠倒。

```sh
"$LEDGER_VENV/bin/artifact-ledger" read-blob --db destination.sqlite --blob-ref blob:quarterly-001-v1 --output copied-v1.txt
"$LEDGER_VENV/bin/artifact-ledger" read-blob --db destination.sqlite --blob-ref blob:quarterly-001-v2 --output copied-v2.txt
"$LEDGER_VENV/bin/artifact-ledger" verify --db destination.sqlite
```

预期新写入返回 `COMMITTED`、`operation_kind=import_bundle`、`result_ref=receipt:quarterly-copy-001`、`replayed=false` 和本次导入时间。读回的 Receipt 恰含三个字段。`import_receipt_id` 与原请求和写入响应的 `result_ref` 一致，`recorded_at` 与本次导入时间一致，`imported_artifact_refs` 与源库的 `["artifact:quarterly-001"]` 一致。即使两次查询返回相同的回执，也要逐项核对。

目标中的原身份、版本、父关系、来源、字节、历史幂等结果和原时间应与源库一致。本次导入另新增 1 Receipt 和 1 成功幂等记录，因此目标总计 4 幂等记录、1 Receipt，其余计数及 40 bytes 保持一致。

```sh
"$LEDGER_VENV/bin/python" - <<'PY'
from pathlib import Path
for label in ("v1", "v2"):
    expected = f"Quarterly report {label}\n".encode("ascii")
    for name in (f"report-{label}.txt", f"copied-{label}.txt"):
        if Path(name).read_bytes() != expected:
            raise SystemExit(f"Unexpected report bytes in {name}")
PY
```

两个文件都要与 §1 固定的样本字节比较。若原文件和副本同时被替换成相同的错误内容，只比较两者会漏检。实际业务应在采纳版本时独立保存预期内容或摘要，见[接入指南 §8](USAGE.md#外部大文件与清单的恢复边界)。

首次导入和重放前后都核对 `import-report.json`、package 和 descriptor 三份原文件的字节保持不变。语义指纹不含传输封装，仅凭 `replayed=true` 无法证明文件原样保留。用这三份文件重放，预期返回原 Receipt、原导入时间与 `replayed=true`，计数不再增加。不要重新导出目标库再当作原 import 请求重试，也不要把导入当作增量同步。同 Artifact 的历史子集、超集或不同分支都会冲突。

后续状态变化的验收反例（不在上面的固定计数主流程中）：若成功导入后，目标又合法登记同一 Artifact 的 v3，在原输入与相关持久内容仍完好的条件下，用原 key/原包重试应返回原 Receipt，不因目标历史已增长而拒绝这次重放。若换新 key 与新的 Receipt ID 导入旧包，则是一次新导入，目标多出的 v3 使完整历史不一致，应返回 IDENTITY_CONFLICT。两条分支都不得新增成功记录或覆盖已有历史；原成功重放先于新导入的历史冲突判断。

## 8. 此示例的验收边界

A1 的历史软件 SHA、wheel 摘要、Python/SQLite 版本、命令/退出码、关键响应和前后计数见 [验证记录](A1_VALIDATION.md)。当前 `tests/installed_walkthrough.py` 从本文提取七份 JSON 输入，执行 27 次已安装 CLI 调用，并运行接入指南第 4 节的 Python 代码块。复现命令见[接入指南 §3](USAGE.md#3-从安装准备到第一次读回)。其他故障与边界测试分别留证，本教程自身不覆盖全部失败模型。

这说明普通业务程序怎样独立复用同一组件和搬运格式。单机同实现的往返不证明真实 NAS 恢复、多个消费者采用、跨厂商替换或第二实现兼容；这些分别由 A2、A3、A4 取得独立证据。
