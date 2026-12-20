# 独立复用与接入指南

状态：**A1 `0.1.0a1` alpha 的独立接入指南**。可以从固定源码构建 wheel，在独立环境安装并运行库或 CLI；当前没有 PyPI 发布。本文不增加公共字段、方法或实现范围，字段与行为以 [公共接口](INTERFACE_PROFILE.md) 为准。实际源提交、构建和运行结果见 [验证记录](A1_VALIDATION.md)，支持矩阵见 [兼容表](COMPATIBILITY.md)。[文档 Gate](PROGRAM_REPOSITORY_DOCUMENTATION_GATE.md) 已为 A1 的 P1–P5 记录 CLOSED。

A1 的读写用法继续适用于当前 `0.2.0a1`；首次安装统一按[安装指南](INSTALL.md)，一致快照、NAS 保存及新目录恢复见 [A2 使用指南](A2_USAGE.md)。维护者的部署验收见 [A2 运行手册](A2_RUNBOOK.md)。本文下方 `0.1.0a1` 安装命令保留为 A1 历史版本示例，不用于当前版本安装。

## 1. 什么情况下复用

“制品”是需要保留精确内容和版本的数字成果，例如报告、数据集、工作流 JSON 或模型输出。Ledger 负责回答：它是哪一个对象、哪一个版本，内容是否完整，以及记录了哪些来源关系。消费者通过独立安装的库或 CLI 使用它，不必接入 Code Driver、模型账号或私有仓库。

| 消费者 | 交给 Ledger 的内容 | 消费者继续负责 |
|---|---|---|
| 普通报告工具 | 报告原文、v1/v2 版本及父关系 | 生成报告、选择对外展示版本、业务发布 |
| 本地知识库 | 原文或抽取结果的精确版本及来源引用 | Evidence、审核、知识状态、索引和检索 |
| 独立 Agent | 本次任务产生的文本、文件或结果版本 | 模型调用、任务状态、结果判断与后续行动 |
| 工作流或 Harness | 流程定义、节点输出及输入来源引用 | 节点执行、跳转、略过、调度和权限 |

完整的非 Code Driver 场景见 [报告 v1→v2 复用示例](REUSE_EXAMPLE.md)。该示例只使用合成报告数据，不需要 Agent 或大模型。

本组件不判断报告是否正确，不认证外部来源，不执行保存的脚本。调用者需要审核、当前版本指针或业务权限时，在自己的应用中管理，引用准确 Version；不直接修改 Ledger 表，也不往公共记录加入私有字段。

## 2. 选择接入方式与数据归属

| 选择 | 接入方式 | 适用边界 |
|---|---|---|
| Python 项目 | 安装后导入 `infra_artifact_ledger`，使用库操作 | 同一进程调用；公开操作、返回值与 `LedgerError` 见接口 §4/§6 |
| 非 Python 项目 | 用语言自身的进程 API 启动 `artifact-ledger`，交换 JSON 文件与结果 | 例如 C++、JavaScript 应用；仍需安装受支持的 Python 运行环境及 CLI，不代表原生 SDK |
| 两个独立项目交换成果 | 源 Ledger 导出 package 与 descriptor，目标 Ledger 整包导入 | 完整、有界的状态搬运；不是增量同步或业务合并 |

默认接入起点是**每个项目独立安装环境、显式选择自己的 Ledger 数据库**。复用同一组件不要求所有项目共用同一数据库，也不自动形成全局知识库。

同一受信域内的多个本机进程若访问同一 Ledger，由上层明确协调一个逻辑写入者，各进程使用自己的连接。项目间若无共同数据所有者，优先保留独立实例，通过明确的包交换分享数据；不要把多个项目随意指向同一文件当作权限隔离方案。

网络共享服务、多租户访问、HTTP API、原生 C++/JavaScript SDK、云同步均不在 A1 交付内。需要这些能力时另行设计消费者适配或后续实现，不从本地 CLI 推导出已经存在的服务。

## 3. 从安装准备到第一次读回

以下顺序适用于当前 alpha，在 [兼容表](COMPATIBILITY.md) 列出的已验证环境复现；使用合成数据开始。

1. 核对实际交付的 wheel、软件版本、来源提交、许可证和兼容证据；没有这些材料时不猜版本号或下载地址。
2. 在使用方项目的独立 venv 中安装该 wheel，不依赖维护者的 checkout 或其他项目的环境。
3. 选择本地可靠文件系统上的新数据库路径，和软件安装目录分开；确认只有一个逻辑写入者。
4. 先按下表完成一个合成报告的闭环，再连接真实业务数据。

**历史 A1 `0.1.0a1` 构建与离线安装。** 新用户按[当前版本安装指南](INSTALL.md)安装后，继续下方操作表和 §4；以下命令仅用于复现 A1 历史版本。把下面四个绝对路径替换为自己的目录。`LEDGER_SRC` 指向 [验证记录](A1_VALIDATION.md) 中固定源提交的完整 checkout；先核对来源 SHA。构建与消费者使用两个不同 venv，数据目录另选。`pyproject.toml` 固定 setuptools/wheel；这里同时固定其构建环境使用的 packaging 版本。准备构建工具这一步需要已配置的包索引，或事先准备的同版本 wheel。

```sh
LEDGER_SRC=/path/to/projects/infra-artifact-ledger
LEDGER_BUILD_VENV=/path/to/venvs/infra-artifact-ledger-build
LEDGER_WHEEL_DIR=/path/to/verified-wheels
LEDGER_VENV=/path/to/venvs/report-tool
git -C "$LEDGER_SRC" rev-parse HEAD
python3.11 -m venv "$LEDGER_BUILD_VENV"
"$LEDGER_BUILD_VENV/bin/python" -m pip install \
  "setuptools==84.0.0" "wheel==0.48.0" "packaging==26.3"
"$LEDGER_BUILD_VENV/bin/python" -m pip wheel --no-build-isolation --no-deps \
  --wheel-dir "$LEDGER_WHEEL_DIR" "$LEDGER_SRC"
python3.11 -m venv "$LEDGER_VENV"
"$LEDGER_VENV/bin/python" -m pip install --no-index --no-deps \
  "$LEDGER_WHEEL_DIR/infra_artifact_ledger-0.1.0a1-py3-none-any.whl"
"$LEDGER_VENV/bin/python" -I -c \
  'import importlib.metadata; print(importlib.metadata.version("infra-artifact-ledger"))'
```

构建成功后消费者安装完全使用本地 wheel，不依赖私有 checkout 或模型服务。执行结果应为版本 `0.1.0a1`；软件包与合同的版本含义分别见 §8。不执行 `pip install infra-artifact-ledger` 猜测公开索引来源。Windows 或其他平台的命令须随其实际验证提供。下列 CLI 操作使用上述消费者 venv 中的可执行文件，避免调用到其他版本。

开发者可在固定 checkout 内复核普通测试和显式资源测试，再从消费者 venv 运行文档闭环。资源测试会真实处理最高 384 MiB 包及 256 MiB 内容，并记录内存峰值，所需内存高于文件大小；运行前查看验证记录中的实测值。普通 discovery 会跳过资源检查，须分别显式执行下面两个资源脚本，才能覆盖内容、字节和累计响应节点的实际限额。

```sh
cd "$LEDGER_SRC"
PYTHONPATH=src "$LEDGER_BUILD_VENV/bin/python" -m unittest discover -s tests -v
PYTHONPATH=src "$LEDGER_BUILD_VENV/bin/python" tests/test_resources.py -v
PYTHONPATH=src "$LEDGER_BUILD_VENV/bin/python" tests/test_response_boundaries.py -v
"$LEDGER_VENV/bin/python" -I "$LEDGER_SRC/tests/installed_walkthrough.py" --repo "$LEDGER_SRC"
```

最后一条命令运行指定 checkout 的[安装验收脚本](../tests/installed_walkthrough.py)。脚本检查库来自消费者 venv，调用已安装的 CLI，并执行下方第 4 节库示例。第 8 节的单 Blob 示例须从源码根目录单独运行。文档仅用于测试，生产运行无需源码仓库。

历史验收记录中的 25 次 CLI 调用对应当时的脚本。当前脚本直接保存教程中七份 JSON 代码块的内容，保留重复字段等输入错误供接口识别。它在[导入后](REUSE_EXAMPLE.md#7-完整导出再导入新的-ledger)增加两次目标库内容根查询，共 27 次 CLI 调用。复现时分别记录脚本提交、安装版本、输出和退出码。

脚本还用已安装的 Python 库查询每次成功写入的幂等记录，按原请求重算指纹，核对操作身份、结果引用和时间。导入后再逐一核对目标库内的三个历史操作和本次导入记录。这些库查询单独执行，不计入 CLI 次数。

导入指纹使用原包中解码后的完整 metadata。传输核对另用整个 package 文件的原始字节计算长度和 SHA-256，与导出响应和独立 descriptor 分别核对。脚本在读取文件和解码 metadata 前分别检查容量。创建目标库前，先核对四个固定兼容标记，再按源库历史、原写入请求和成功记录核对八个记录集合及顺序，按两份原始报告核对 payload。

建库前、导入和重放前后都分块比对原请求、package 和 descriptor 的全部字节。首次导入与重放时，脚本还按原请求、写入响应和源库 Artifact ID 核对读回的完整 Receipt。只比较目标库的两次查询，可能漏掉两次都读错同一个回执的情况。

源库和目标库的历史若同时漏掉同一条来源关系，两份结果仍会相等。脚本按原请求逐条读取 Artifact、Version 和 ProvenanceLink，核对各自的字段，保留各条记录自己的登记时间，再按[接口约定](INTERFACE_PROFILE.md#4-拟议-python-与-cli-表面)的 ID 顺序检查库和 CLI 的完整历史。

| 次序 | 消费者动作 | 使用既有操作及确认点 |
|---|---|---|
| 1 | 初始化新的 Ledger | `initialize` / `init`；已存在目标拒绝。以后用 `open` 或命令的 `--db` 指向既有目标 |
| 2 | 生成并保存报告身份及本次请求 | `create_artifact` 通过 `execute` / `write` 提交；身份、scope、key 由调用者保存 |
| 3 | 登记 v1 及精确内容 | `append_version`；提供版本、内容记录、实际 bytes 及 SHA-256/长度；首次版本可无父 |
| 4 | 保存本次成功结果 | 核对 `COMMITTED`、`commit_state`、`result_ref`、`recorded_at`、`replayed`；保留准确 Version ID |
| 5 | 生成并登记 v2 | 新 Version ID 和新操作 key；父引用显式指向 v1；v1 内容继续保留 |
| 6 | 读回指定版本 | `get_record` 读取 Version，再按其引用读取 ContentRoot；需要时读取 Manifest，定位 BlobRef |
| 7 | 读取并校验真实内容 | `read_blob` / `read-blob`；CLI 选择明确的新输出文件；不能把只读 metadata 当成 bytes 已校验 |
| 8 | 核对历史及重试 | `get_history`、`get_operation`；原请求重放保持原结果，行为见下文 |
| 9 | 结束与重新打开 | 关闭库 handle；新进程再次打开并读回；需要全库检查时调用 `verify` |

每一步的完整输入和预期结果见 [报告示例](REUSE_EXAMPLE.md)；库/CLI 对照见 [接口 §4](INTERFACE_PROFILE.md#4-拟议-python-与-cli-表面)，写请求见 [接口 §5](INTERFACE_PROFILE.md#5-写请求与三类操作)。这些步骤不引入 `latest`、`current`、自动 merge 或新的便捷写 API。

## 4. Python 与跨语言调用约定

Python 消费者从包根导入 `initialize`、`open` 和需要处理的 `LedgerError`；其余操作在返回的 handle 上调用，不读取 SQLite 表布局或导入内部模块。写请求为严格 UTF-8 JSON bytes；payloads 使用 BlobRef 到不可变 bytes 的映射；不适用的传输参数省略。库 handle 在使用后关闭，并由创建它的线程使用。具体参数和返回类型沿用接口 §4，本文不重新定义签名。

**Python 接入示例。** 先按 [报告示例](REUSE_EXAMPLE.md) 准备 `create-report.json`、`append-v1.json`、`append-v2.json` 和两份 `report-v1.txt` / `report-v2.txt`。下面使用另一尚不存在的 `python-source.sqlite`，不与 CLI 示例的库混用。本例的两次 append 各新增一个直接指向 Blob 的内容根。第 3 节的隔离安装 walkthrough 会执行这个代码块。

```python
import json
from pathlib import Path
from infra_artifact_ledger import initialize, open as open_ledger

def matches_record(stored, original):
    timestamp = stored.get("recorded_at")
    return (isinstance(timestamp, str) and bool(timestamp)
            and stored == dict(original, recorded_at=timestamp))

def check_first_write(ledger, request, result, kind, ref):
    req = json.loads(request)
    operation = ledger.get_operation(req["idempotency_scope_ref"], kind, req["idempotency_key"])
    saved = operation["idempotency_record"]
    expected = {"status": "COMMITTED", "commit_state": "committed",
                "operation_kind": kind, "result_ref": ref,
                "recorded_at": saved["recorded_at"], "replayed": False}
    if saved["result_ref"] != ref or result != expected or result.get("replayed") is not False:
        raise RuntimeError(f"Unexpected write response for {ref}")
    original = req["body"]["artifact" if kind == "create_artifact" else "version"]
    if not matches_record(operation["result"], original):
        raise RuntimeError(f"Stored result differs from request for {ref}")

create_request = Path("create-report.json").read_bytes()
artifact_id = json.loads(create_request)["body"]["artifact"]["artifact_id"]
inputs = []
parents = []
for label in ("v1", "v2"):
    request = Path(f"append-{label}.json").read_bytes()
    body = json.loads(request)["body"]
    version = body["version"]
    (root,) = body["content_roots"]
    data = Path(f"report-{label}.txt").read_bytes()
    if version["artifact_id"] != artifact_id or version["parent_version_refs"] != parents:
        raise RuntimeError(f"Unexpected report or parent for {label}")
    if data != f"Quarterly report {label}\n".encode("ascii"):
        raise RuntimeError(f"Unexpected sample bytes for {label}")
    if root["kind"] != "blob" or root["content_root_ref"] != version["content_root_ref"]:
        raise RuntimeError(f"Unexpected content root for {label}")
    inputs.append((request, body, data))
    parents = [version["version_id"]]

v1, v2 = (body["version"]["version_id"] for _, body, _ in inputs)
first, second = (body["provenance_links"] for _, body, _ in inputs)
derived = {"namespace": "demo", "relation_id": "derived_from", "relation_version": "1"}
if (first or len(second) != 1 or second[0]["subject_version_ref"] != v2
        or second[0]["relation_ref"] != derived
        or second[0]["object"] != {"kind": "artifact_version", "ref": v1}):
    raise RuntimeError("Expected v2 to be derived from v1")

with initialize("python-source.sqlite") as ledger:
    created = ledger.execute(create_request)
    check_first_write(ledger, create_request, created, "create_artifact", artifact_id)
    for request, body, data in inputs:
        blob_ref = body["content_roots"][0]["blob_ref"]
        result = ledger.execute(request, payloads={blob_ref: data})
        check_first_write(ledger, request, result, "append_version", body["version"]["version_id"])

with open_ledger("python-source.sqlite") as ledger:
    for _, body, data in inputs:
        expected = body["version"]
        version = ledger.get_record("version", expected["version_id"])
        if not matches_record(version, expected):
            raise RuntimeError("Version does not match the original request")
        root = ledger.get_record("content_root", version["content_root_ref"])
        if root["kind"] != "blob" or [root] != body["content_roots"]:
            raise RuntimeError("Unexpected content root or BlobRef")
        if ledger.read_blob(root["blob_ref"]) != data:
            raise RuntimeError("Report bytes differ")
    verification = ledger.verify()
    counts = dict(artifacts=1, versions=2, content_roots=2, blobs=2, manifests=0,
                  provenance_links=1, idempotency_records=3, import_receipts=0)
    totals = (verification["verified_blob_count"], verification["verified_byte_length"])
    if (any(type(n) is not int for n in (*verification["counts"].values(), *totals))
            or verification["counts"] != counts or totals != (2, 40)):
        raise RuntimeError("Incomplete two-version report")
    links = ledger.get_history(artifact_id)["provenance_links"]
    if len(links) != 1 or not matches_record(links[0], second[0]):
        raise RuntimeError("Stored provenance differs from the original request")
```

本例在新库中创建一份报告并追加两个版本。每次按原操作查询，核对回执中的结果引用、时间和布尔值 `replayed=false`。正常恢复时，原请求返回 `replayed=true` 仍可表示成功，按 §6 核对。两个版本、40 字节、父引用和 `derived_from` 来源关系是[这份合成报告](REUSE_EXAMPLE.md#5-精确读取与内容核对)的预期。只看总数会漏掉父引用缺失的情况。

不要把读回放进 `assert`，Python 的 `-O` 和 `-OO` 会跳过整个表达式。单独运行本例时显式检查仍生效。第 3 节的 walkthrough 自身依赖断言，须按原命令运行。

真实程序还须按 §5 保存这些输入和业务版本引用。示例抛出的 `RuntimeError` 表示调用方发现不符，不能据此判定写入未提交。领域失败由既有 `LedgerError` 携带 `code`、`commit_state` 和可选 `details` 抛出，异常后的核对流程见 §6。两次上下文之间已关闭再打开连接。跨进程重启证据另按 P5 执行。

`with` 只管理连接，不把块内的三次 execute 合成一个事务。如果 v2 登记失败，已经成功的 create 和 v1 仍保留；先核对各次原请求，再决定后续业务动作。不要直接重跑整个初始化块：`python-source.sqlite` 已存在时 initialize 会拒绝，应按当前状态使用 open 和原请求恢复。append 复用全部既有内容而无需传入 bytes 时仍显式传 `payloads={}`；新空 Blob 则须传对应的 `b""`，二者含义不同。

非 Python 消费者先形成请求文件和需要的 payload-map，再通过进程 API 提交 CLI。可执行文件路径与操作选项由应用固定，路径和值作为独立 argv 元素传递；使用 `shell=false` 或该语言等价的直接进程启动方式，不拼接 shell 命令。payload-map 的 `input_path` 只用于读取文件，不成为制品身份。

CLI append 总是提供 `--payload-map`；全部复用既有 bytes 时文件内容为 `[]`。登记新空 Blob 时仍提供对应条目，input_path 指向空文件；具体允许和必需选项以接口 §4 为准。

当前 Linux CLI 从调用者明确指定的**普通文件**读取请求、payload-map、内容和包。请将 `read-blob` 和 `export` 的输出放在支持硬链接的受控本地目录。打开数据库前，CLI 会核对输出目录与文件名。输出不得使用当前数据库或其 `-journal`、`-wal`、`-shm` 路径。包和描述文件也必须是两个不同的目标，即使通过不同的目录链接指定。名称冲突返回 `INVALID_INPUT/not_applicable`。

初始化数据库和发布 CLI 输出都需要可访问的 Linux `/proc/self/fd`。程序通过已持有的文件描述符在核对过的目标目录内建立硬链接。即使暂存名称此时改指另一文件，也不会把替换文件链接到目标。无法通过描述符发布时会报错，不会改用暂存路径重试。此时原文件可能已经发布，请先核实现场。

`read-blob` 和 `export` 会在检查输出目标前记住数据库路径、主文件和日志所在目录的身份，在连接 SQLite 前、首次读取前和输出期间复核。若预检后路径改指另一座带回滚日志的库，检测到变化后会拒绝操作，避免意外触发该库的恢复。CLI 在目标目录内写入并回读暂存文件，再发布新文件。连接关闭后，CLI 通过仍持有的文件描述符分块比对每份输出的字节。所有输出复读并关闭后，再逐一核对路径、文件身份、大小、修改时间和状态变更时间。发现数据库改指或已发布文件变化时报告 `IO_ERROR/not_applicable`。请检查实际文件，再选择新的目标重试。

`export` 仍然分两次发布。若第二个文件写入失败，第一个文件可能已经存在。只在确认包和描述文件相互匹配后使用它们。末次核对只能发现文件系统元数据可见的变化，无法提供两个文件同一时刻的原子快照。请避免其他进程同时修改输出。实际平台边界见兼容表。

Python `initialize` 和 CLI `init` 同样要求支持同目录硬链接及目录 fsync 的本地文件系统：先在私有临时目录内建好完整数据库，再拒覆盖地发布新目标。目标或同名 `-journal`、`-wal`、`-shm` 侧车已存在时拒绝初始化，保留原文件。初始化时按创建时的设备号和 inode 核对临时文件及发布后的目标，重开时在 SQLite 读取前再核对。清理时只移除身份相符的临时库和空目录。临时路径被替换或目录中出现其他文件时会保留现场，须先核实归属。路径检查与文件操作分属不同的系统调用，请使用受控目录。发布后的目录同步、临时清理或重开失败会报告错误，但目标可能已经存在；先用 `open` 核对该目标，不要自动删除后重试初始化。

打开或初始化后重开本地库时，A 会用当前 Python 解释器运行安装包中的 `_sqlite_header.py`，在 SQLite 首次读取前核对文件身份、文件头中的应用编号、版本和日志模式。子进程只读前 100 字节，避免关闭文件描述符时释放调用进程其他连接的 SQLite 锁。请保留该文件并允许本地启动解释器。启动失败或超过 5 秒会报告 `IO_ERROR`。

A 和独立 B 都要求使用 SQLite 的 DELETE 日志模式。打开时及每次开始读写事务前会核对主文件身份和日志目录项。若发现 `-wal`、`-shm` 或非常规的回滚日志（如符号链接、多硬链接），请保留现场并核实来源。单链接普通 `-journal` 可能属于正在运行或中断的合法写入，由 SQLite 按锁和恢复规则处理。请勿把其他库的日志放在同名位置，文件头检查不能证明回滚日志的归属。

打开时和事务内都检查各自的本地格式，包括表、索引、约束、视图和触发器。不要直接修改 SQLite schema。请通过同一固定路径使用数据库，不要切换目录链接或从另一处硬链接访问主文件。即使文件的设备号与 inode 相同，不同目录下的 SQLite 日志也可能不同。两套实现都记录解析后的路径，并分别核对主文件和所在目录的设备号与 inode。即使新目录仍叫原名，且包含原主文件的硬链接，也会拒绝沿用已选的库。事务提交或结束读事务、重放事务的前后都会复核。路径检查和 SQLite 操作是分开的，仍需使用受控目录。

CLI 在成功关闭数据库连接后还会复核一次。如果此时路径发生变化，命令会报告错误。初始化可能已经发布目标，请先核实原文件的位置和归属。写入和重放要按回执中的提交状态处理。如果操作本身已经失败，保留原错误。

检测到路径改指时，按事务的实际结果处理。

- 读取返回 `IO_ERROR/not_applicable`。
- 新写入尚未提交且已确认未写入或回滚时，返回 `IO_ERROR/not_committed`。
- 提交已确认，或重放时已确认原请求成功，返回 `IO_ERROR/committed`，保留原幂等身份、结果引用和记录时间。先定位原库，再用原请求查询或重放，避免向新库重复写入。
- 无法确认提交或回滚时，仍按 `DURABILITY_UNKNOWN/unknown` 处理。

CLI 接入应按以下顺序处理结果：

1. 分别捕获 stdout、stderr 和退出状态；同时消费两个输出通道，避免诊断输出阻塞进程。
2. 按[接口 §4](INTERFACE_PROFILE.md#4-拟议-python-与-cli-表面)检查 stdout 的原始字节，要求一条紧凑 UTF-8 JSON 和结尾 LF。Python 的 `str.splitlines()` 还会拆开字符串内部合法的 U+0085、U+2028 和 U+2029，不能用它判断响应条数。stderr 单独保留。实际 Blob 内容由 `read-blob` 写入显式输出文件。
3. 同时核对退出码、`status` 和 `commit_state`；成功写入为 `COMMITTED`，读取等操作为 `OK`，各字段形状见接口 §6。
4. stdout 缺失、截断、解析失败或进程超时属于结果尚未取得；不能仅凭非零退出码推断写入未提交，转入原请求核对。

`--help` 是面向人的说明入口，输出普通帮助文本并退出 0；它不执行 Ledger 操作，也不属于上述机器 JSON 结果。消费者调用业务命令时不要把帮助输出当作成功 envelope。

幂等查询通过 `operation --request FILE` 传递 JSON，文件只包含接口规定的 scope、kind、key。合法 key 可能包含 JSON 转义的控制字符，不能改成 argv 的 key 参数或自动剔除字符。

## 5. 消费者必须保留什么

| 保留内容 | 用途与责任 |
|---|---|
| 业务对象到 Artifact ID 的映射 | 调用者生成并保存稳定身份；文件名、摘要或数据路径不能替代该 ID |
| 实际采用的 Version ID | 报告页面、知识条目或任务结果保存精确版本引用；哪个版本用于业务由消费者决定 |
| 外部文件的业务清单所用引用（如适用） | 采纳版本时独立保存 §8 所列引用、清单摘要和解析约定。复用既有内容根时，保留首次登记该根和关联记录的依据。经 Manifest 选取内容时另存业务实际选中的 `entry_key`，仅凭原请求和文件字节可能无法还原这次选择 |
| 原 scope、operation_kind、key 与原请求 | 同一次操作提交前保留，核对或重试继续使用；新业务操作另用新 key，不能拿新 key 猜测重建旧操作 |
| append 的原始内容 bytes | 保持与原请求的摘要、长度和 BlobRef 对应；不能把后来覆盖的同名文件当成重试输入 |
| import 的原 package、descriptor 与请求 | 导入核对/重试使用原输入；重新导出得到的新包不等于原包 |
| 成功结果或尚未核实的结果状态 | 保存原 `result_ref`、时间与可定位诊断；查询完成后更新消费者自己的状态 |

这些是调用者完成接入与恢复核对的责任，不新增 Ledger 字段，也不要求 Ledger 与消费者数据库组成跨库事务。消费者自行安排请求与业务引用的保存方式，使进程重启后仍能定位原请求。成功重放的 `replayed` 是响应信息，不是新历史事件。

## 6. 失败后如何继续

错误全集和精确语义见 [接口 §6](INTERFACE_PROFILE.md#6-指纹重试提交与错误)。调用者按结果分支处理，不把每种错误统一当作“再提交一次”。

| 已观察到的结果 | 消费者的下一步 |
|---|---|
| `COMMITTED`，包括 `replayed=true` | 使用原成功结果；重放不会增加 Version 或 Receipt |
| `BUSY` 且 `not_committed` | 本次已确认未提交，可稍后用原请求、原 key 重试 |
| `DURABILITY_UNKNOWN`、无 JSON、响应通道失败 | 保留原 ID/key/输入；用 `get_operation` 核对或重试原请求，不另造身份 |
| `IO_ERROR` / `INTERNAL_ERROR` 且 `committed` | 已确认提交，保留返回的原结果引用；核对原请求后继续，消费内容前仍须读取并校验 bytes，不为补响应追加版本 |
| 身份或幂等冲突 | 查明调用者映射、请求或历史差异；不自动改名、换 key 或覆盖历史 |
| `INTEGRITY_FAILURE` | 停止宣称内容完整；保留错误并调查；重试不能修补已经提交的历史 |
| 版本/profile 不支持或资源超限 | 调整明确支持的输入或兼容方案；不截断内容、伪造版本或静默降级 |

`get_operation` 未找到不证明仍在运行或恢复中的旧调用永远不会提交。判定旧调用未提交前，须确认其已停止、连接已恢复并核对提交状态；整个核对过程保留原请求身份。若原成功内容后来损坏，错误可为 `commit_state=committed`，不能据此否认原成功。

A、B 的 SQLite 连接均设置 5 秒的锁等待时间，短暂读锁释放后可在原事务内继续提交。这个设置不保证每次都等待满 5 秒，也不限制整次调用的总耗时。写入遇到锁冲突时，按实际返回的 `commit_state` 处理，只有确认本次未提交才能按 `BUSY/not_committed` 处理。

按原三元组查不到时，A、B 会在同一读事务内逐条核对成功操作记录及其索引。索引与记录不符时，查询返回 `INTEGRITY_FAILURE/not_applicable`，须保留现场核查。核对耗时随操作记录数增加，不读取正文。SQLite 中断本次读取时，查询返回 `IO_ERROR/not_applicable`，应保留原请求并在恢复读取后重新核对。若记录和索引一起丢失，单靠该库的查询无法还原原提交事实，仍需比对独立保存的回执或备份。

如果成功记录仍在，但结果引用已失效、指向错误类型或所需的内容根缺失，查询操作或相关历史会报告 `INTEGRITY_FAILURE/not_applicable`。保留原请求和现场，先核对元数据。若只有正文的字节损坏，仍能查询历史提交，读取正文时会报告完整性错误。

查询制品历史时，两套实现都会先核对同一快照中的元数据，再判断制品是否存在。制品记录丢失但仍有指向它的版本或成功回执、索引文本损坏、单个版本引用的不同 Blob 声明总量超过 256 MiB，均属于已存数据的完整性错误。正常缺失仍返回 `NOT_FOUND`。历史查询未命中也有全库元数据核对的开销。

有些缺失只能从原请求发现。例如，来源关系整条丢失后，其余记录的引用可能仍能全部解析。原追加请求或原导入包中若包含该关系，重放会返回 `INTEGRITY_FAILURE/committed`，保留原结果身份。核对时请保留原请求、原包及描述文件，勿用当前导出替换原包。

首次追加版本时，清单里每个新 Blob 都要提供字节。漏传时返回 `INVALID_INPUT/not_committed`，不进入已有内容的字节核验。

追加版本被拒绝时，先确认出错的是哪一层。下表每行只改变一个条件，均为 `not_committed`。

| 追加请求中的问题 | 返回码 | CLI 退出码 |
|---|---|---|
| 同一请求重复声明一条记录的 ID，或不同类型的记录占用同一 ID | `IDENTITY_CONFLICT` | 4 |
| 传入本版未使用的内容根、清单或 Blob 记录，或在载荷映射中重复提供同一 BlobRef | `INVALID_INPUT` | 2 |
| 本版引用的内容不存在，或来源关系的主体没有指向本次新版本 | `INTEGRITY_FAILURE` | 5 |

清单内不同的条目键可以引用同一 Blob。不要为每次引用重复声明 Blob 记录或重复交付字节。

重放引用多个已有 Blob 的版本时，先核对这次重传的所有字节，再逐个核验库内内容。例如，清单引用甲、乙两项，库内甲已损坏，本次重传的乙也有误。此时返回 `INTEGRITY_FAILURE/not_committed`，原提交记录仍保留。用正确的原输入重放时，库内甲的损坏会触发 `INTEGRITY_FAILURE/committed` 并保留原 `result_ref`。两次都不会修补旧内容或增加版本。

成功查询也有边界。get_record/get_history/get_operation 返回 metadata，查询成功不代表关联 bytes 当前完整。先匹配原幂等身份与请求指纹。取用内容时按原引用调用 read_blob，检查整库时用 verify。若本次 append 仅引用既有内容根，指纹不会展开所引用的记录。恢复时还须按[第 8 节](#外部大文件与清单的恢复边界)核对这些记录及外部对象。提交后仅 Blob bytes 损坏时，原成功操作仍可能查到，内容校验应失败。

整库校验 `verify` 会检查内容与 Blob 记录的对应关系。长度为零的 Blob 也要有实际的空内容。如果某个 Blob 缺少内容，或其他类型的记录占用了内容位置，校验和完整导出都会失败。新写入不会补齐或删除这些内容。已确认的请求在重放时发现这种损坏，仍会带回 `committed` 和原回执身份。

遇到无法解码的元数据时，只要原读事务仍可用，校验会继续检查同一视图内可识别的 Blob。报告最多列出 100 项失败，超出时 `truncated` 为 `true`。无效标识可能只显示为 `blob`。如果读取本身因锁或 I/O 故障中断，请先恢复读取条件再检查整库。若持续中断也阻止了读事务回滚，读锁可能保留到句柄关闭。此时请关闭句柄，待中断条件解除后重新打开。

## 7. 数据交换、本地与云上边界

独立实例间的交换顺序为：源库 `export_bundle` / `export` → 保存配套 package 与 descriptor → 在目标新库以 `import_bundle` 提交 → 核对 Receipt、精确记录和实际 bytes。传输方式由消费者安排，Ledger 不自动联网。完整格式见 [接口 §7](INTERFACE_PROFILE.md#7-完整字节包与导出)。

对于**新导入**，目标已有相同 Artifact 时，身份、全部版本及来源历史必须完全一致。子集、超集、不同分支均冲突。新导入会增加本次 Receipt 和成功幂等结果，目标记录总数可以与源库不同。

对于**已成功导入的重放**，按[原请求、原包和原 descriptor](REUSE_EXAMPLE.md#7-完整导出再导入新的-ledger)核对。即使目标后来追加了版本，只要原输入和已提交内容仍通过校验，就返回原 Receipt，不新增记录。重放不会同步后续版本。

A1 首个 backend 依赖本机可靠文件系统和单一受信数据域。云主机可以成为同类本机部署的候选位置，但其具体系统、持久磁盘和故障行为仍需验证；临时云容器中的文件不能直接称为长期保存。A1 不让多机共同写 NAS 挂载的同一个 SQLite 文件。

未来替换成本地其他实现或云商业产品，须核对相同接口行为、支持范围和完整状态搬运，不能只修改连接地址就宣布可替换。独立第二实现的替换证据属于 A4；NAS 一致快照与新目标恢复属于 A2，普通 export/import 不替代它们。

## 8. 容量与版本检查

接入前按 [接口 §3](INTERFACE_PROFILE.md#3-资源限额) 估算输入。单 Blob 最多 64 MiB；单次传入 payload 最多 256 MiB；新 Version 的完整内容闭包也最多 256 MiB，并包含复用 Blob。请求、payload-map、metadata 和普通响应各有 8 MiB JSON 限额；完整 package 最多 384 MiB，解码 payload 总量最多 256 MiB，descriptor 最多 4 KiB。

整库历史可以增长，但 A1 只能导出仍能装入一个 package 的完整 Ledger；超限就拒绝，不自动分片或挑选历史。大型模型权重或长期海量知识内容不能仅凭“制品”这个名称被视作首版适用对象；序列化上限也不等于内存峰值。

| 版本层次 | 当前实现与接入要求 |
|---|---|
| 软件包版本 | 当前安装为 `0.2.0a1` alpha，按[安装指南](INSTALL.md)从固定源提交构建 wheel；本指南的 A1 历史安装记录为 `0.1.0a1`，两者均未发布 PyPI 包 |
| 公共 metadata 合同 | `contract_version=0.1.0`，状态 `candidate`；固定兼容标记不要求访问私有来源 |
| 行为 profile | `bounded-local-v0.1`；确认操作和上限，不把有相似 API 的产品自动视为兼容 |
| 传输封装 | `transport_version=0.1.0`；package 与 descriptor 均须支持并验证 |
| 本地存储格式 | `storage_schema_version=1`；未知格式拒绝打开，无自动 migration |
| 运行平台 | 最低 Python 3.11；Linux/Python 3.11 为 A1 必验，3.12 是附加项；其他平台未验不宣称支持 |

升级或软件回退前核对 [兼容表](COMPATIBILITY.md)，不直接降级数据库或复制变化中的 SQLite 文件。首个 alpha 没有旧版升级/降级兼容通过声明；未验证的平台仍保持未验证。

### 外部大文件与清单的恢复边界

先按实际字节数核对单个 Blob，再核对版本闭包和传输总量。举例来说，按总码率 10 Mbit/s 估算，60 秒约为 75,000,000 bytes（71.5 MiB），超过单 Blob 限额。准确大小以最终文件为准。拆成多个 Blob 仍受版本闭包和整包上限约束，A1 不提供自动分片或重组。

如果应用在外部保管大文件，可以把**描述文件的业务清单本身**作为普通 Blob 保存。清单应能定位负责保管的存储、稳定对象标识和不可变版本，并记录字节数、摘要算法与摘要。若同一位置可被重写，应另存能锁定该版本的标识。外部版本、保留期限、权限和备份由相应保管方维护。不要把路径或摘要当作 Artifact 身份，也不要把外部对象登记成已有本地载荷的 Blob。业务清单内容不扩展公共 metadata 或 A1 Manifest 字段。

恢复时分两步核验，分别记录结果。

1. 从预期来源打开原库或经核验的恢复副本。用 [`get_record`](../src/infra_artifact_ledger/service.py#L156-L161) 逐项查下表中的记录，与恢复前独立保存的依据比对。用 [`read_blob`](../src/infra_artifact_ledger/service.py#L208-L211) 读取业务清单，核对原始字节摘要后再解析。依据缺失或任一项不符时，先停止并核对来源，不能用待验副本补出预期值。
2. 在原工作目录不可用的条件下，从独立备份恢复对应外部对象，先核对保管方、对象标识与不可变版本，再核对取回字节的长度和摘要。同路径替换成等长文件、对象丢失或读取被拒时，都不能报告外部文件恢复成功。清单可读与外部对象可取回应分别展示。

| 查找步骤 | 与原始记录比对的内容 |
| --- | --- |
| 指定 Version | `version_id`、`artifact_id` 和 `content_root_ref` |
| 该 ContentRoot | 内容根标识、`kind` 和对应的 `blob_ref` 或 `manifest_ref` |
| 经 [Manifest](INTERFACE_PROFILE.md#22-七类记录) 取 Blob 时 | 核对原 Manifest 标识和有序条目摘要。按原 `entry_key` 逐字符精确匹配，再核对目标 `blob_ref` |

**不同摘要有不同的核验对象。** 经 A2 快照恢复时，先用[创建时独立保存的摘要](A2_USAGE.md#2-准备目录数据库和摘要)核对归档及恢复库，再查业务清单。多个字段都可为 SHA-256，不能因格式相同而混用。

| 核验对象 | 应比对的内容 |
| --- | --- |
| A2 快照 | `verify`、`restore` 的 `expected_manifest_sha256` 对应快照的 `manifest.json` |
| 恢复出的数据库 | 在消费者写入前，用 `check_restore` 的 `expected_database_sha256` 核对数据库文件 |
| A1 Manifest（使用时） | [条目摘要](INTERFACE_PROFILE.md#24-状态闭包)覆盖有序 entries 的规范表示，不覆盖各 Blob 实际内容 |
| 业务清单 Blob | 与预期清单的原始字节摘要核对，解析后才取得外部对象信息 |
| 外部对象 | 另取指定对象版本的实际字节，按业务清单中的算法、长度和摘要检查 |

在临时合成库中创建、校验并恢复快照，交叉检查 A2 的 `verify` 和 `check_restore`。每个入口传入相应摘要时通过，分别误用其余四种摘要时均返回 `INTEGRITY_FAILURE`。此例使用文件系统分类替身。若恢复返回 `PUBLICATION_UNKNOWN` 或丢失响应，按[失败处理](A2_USAGE.md#6-失败后怎么做)保留目标与原记录，在原路径核对。事后 `check_restore` 成功只能证明当次核对的状态，不能追认此前发布成功，也不表示外部文件已恢复。

**先验证选对了清单。** 为模拟选错库，合成包 A、B 故意复用相同的 Artifact、Version、ContentRoot 和 Blob 标识，第二版清单分别指向 `rev-2` 和 `rev-9`。分别导入空库后，两库均通过自检，版本历史相同，清单等长但摘要不同。实际使用须按[身份约定](INTERFACE_PROFILE.md#1-版本身份与能力边界)分配不冲突的标识，独立保留原引用和摘要。

在已成功导入 A 的目标库中，用以下三种输入对照。两份包各自配有匹配的 descriptor，导入请求未额外提供指纹。两个冲突场景只用于测试，遇到冲突应核对原输入，不要改 key 重试。

| 导入输入 | 预期结果与原因 |
| --- | --- |
| A 的原请求配 B | `IDEMPOTENCY_CONFLICT`。原幂等三元组已绑定 A，B 的 metadata 使请求指纹改变 |
| 独立的新请求配 B，使用未占用的 key 和 Receipt ID | `IDENTITY_CONFLICT`。同一 BlobRef 对应了不同的清单摘要 |
| A 的原请求配 A | `replayed=true`，返回原 Receipt 和导入时间 |

前两次均为 `not_committed`，原成功记录和清单仍保留。两种冲突在 CLI 中都退出 4，应读取响应的 `code` 区分。若将 B 错配 A 的 descriptor，完整性检查先报 `INTEGRITY_FAILURE`。若 B 配有正确的 descriptor，但请求中显式附上 A 的原指纹，校验先报 `INVALID_INPUT`。详见[指纹与重试规则](INTERFACE_PROFILE.md#6-指纹重试提交与错误)。

**复用内容根时，第二版的回执能证明什么？** 即使直接引用 Blob，更换内容根标识或 BlobRef 后，读出的字节也可能完全相同。经 Manifest 选取内容时，还要核对条目。

本例第一版登记了内容根、Manifest 和两个内容相同的 Blob。第二版只引用已有内容根，`content_roots`、`manifests` 和 `blobs` 均为 `[]`，传入 `payloads={}`。计算第二版的[请求指纹](INTERFACE_PROFILE.md#6-指纹重试提交与错误)时会纳入内容根引用，不展开第一版的条目。导入后重放会检查库内的内容，但无法据此推断业务当初选了哪一项。

合成用例用四个键引用两个 Blob。按[容量规则](INTERFACE_PROFILE.md#3-资源限额)，同一版本内重复引用同一 BlobRef 只计一次，不同 BlobRef 即使字节相同也分别计量。`A` 和 `a` 指向同一 Blob，无法从 BlobRef 倒推选中的键。另两个键的 Unicode 码点分别为 `U+00E9` 和 `U+0065 U+0301`，显示相近却指向不同 Blob。本例选中后者，查找时须保留原字符序列。

在独立合成库中分别改变第一版的记录，固定登记时间和第二版请求。以下各库的第二版操作记录相同，自检和重放都通过，选中条目的清单字节也相同。对照采纳时独立保存的依据，才可发现下列差异。

| 第一版的变化 | 核对 Manifest 标识、条目摘要和选中条目的 BlobRef 时发现的差异 |
| --- | --- |
| 未改变 | 无 |
| 只更换 Manifest 标识，内容根随之指向新标识 | Manifest 标识 |
| 只颠倒条目顺序并重算摘要 | 有序条目摘要 |
| 让选中的键指向另一个内容相同的 Blob 并重算摘要 | 有序条目摘要、该键对应的 BlobRef |

实际恢复时，先核对原 Manifest 标识、有序条目摘要、业务选中的 `entry_key` 和该键对应的 BlobRef。任一依据缺失、键找不到或引用不符，都要在调用 `read_blob` 前停止。即使 `A` 和 `a` 指向同一个 Blob，也不能用其中一个替代另一个。

合成回归同时检查实际读取次数和传入的 BlobRef。两种有效选择各读取一次，参数不同。被拒绝的选择不发起读取。测试另做独立的字节对照，用来说明选错引用也可能读到相同内容。

**清单字节一致后，仍要确认含义唯一。** Ledger 将业务清单作为普通 Blob 保存。合成反例在同一个 JSON 对象中先写 `"version":"rev-9"`，再写 `"version":"rev-2"`。即使原始字节和摘要完全一致，取首值和取末值的读者仍会选中不同版本。

以下格式仅用于本例，应用在采纳和恢复时都按同一约定检查。先用独立保留的清单摘要核对原始字节，再解析 UTF-8 JSON。读取外部对象前先确认清单字段完整、含义明确。

- 清单恰含五个字段。`store`、`object_id`、`version` 是非空 Unicode 字符串，`byte_length` 是非负整数，`digest` 描述外部对象的字节。
- `digest` 恰含 `algorithm` 和 `value`，前者为 `sha256`，后者由 64 个小写十六进制字符组成。两层对象都拒绝重复、缺失和额外字段。字段顺序和空白可以不同，但每份清单都要与各自留存的原始字节摘要匹配。
- 核对后保留不可变的预期身份、长度和摘要。遇到未知格式时停止，按采纳时的格式约定核对。其他应用可以另定清单格式，无需改变 Ledger 的公共字段。

**清单校验通过后，还要核对外部对象。** 合成示例使用 A1 导出、导入一份只包含业务清单的 Ledger，再由调用方提供外部对象读回结果。第二版清单指向 `item-7` 的 `rev-2`，外部对象内容为 `sample-A`（UTF-8、无换行）。将保管方实际返回的身份和字节与清单对照，不用清单中的预期值填补缺失的读回信息。

| 外部读回 | 预期处置 |
| --- | --- |
| 未取得对象 | 记为缺失或不可读，不宣称恢复 |
| 取得零字节，清单预期 8 字节 | 长度不符，拒绝。不能按缺失处理 |
| 保管方不符，其余标识和字节均相同 | 来源不符，拒绝 |
| 版本相同，内容变为 `sample-B` | 等长但摘要不符，拒绝 |
| 字节相同，换成另一对象 | 身份不符，拒绝 |
| 对象相同且字节相同，读到 `rev-1` | 版本不符，拒绝 |
| 正确对象和版本，末尾多一个字节 | 长度不符，拒绝 |
| 身份、版本、长度及摘要都符合 | 记录本次核验成功，后续实际使用仍需检查权限 |

把 `LEDGER_BUILD_VENV` 设为本机项目环境的绝对路径，从源码根目录运行[合成回归](../tests/test_external_payload_example.py)，可复查两类冲突、原请求重放、直接引用和经 Manifest 复用的内容根、清单格式及上表八种读回条件。外部对象由本地样本提供，未连接实际存储。

```sh
PYTHONPATH=src "$LEDGER_BUILD_VENV/bin/python" -m unittest discover -s tests -p 'test_external_payload_example.py' -v
```

**核对实际使用的字节。** 2026-12-13 用临时库补验上表八种条件。另在核对 `sample-A` 后，将同一路径替换成等长的 `sample-B`。清单和库自检未变，按路径重新打开得到的内容却与已核对的摘要不符。应用应消费刚刚核验的同一份不可变数据。若需重新取回，应锁定对象版本并重新核对。对大文件可以先写入受控暂存区，核对完整长度与摘要后再交付。这项合成验证未连接外部存储。

**零字节也有载荷。** 同轮用新空 Blob 验证 [A1 写入](#4-python-与跨语言调用约定)。漏传对应条目返回 `INVALID_INPUT`，传入一个非空字节返回 `INTEGRITY_FAILURE`，两次均未提交。随后在原请求中传入对应的 `b""`，写入、重放、导出、导入和空内容读回均成功。重放时 `replayed` 从 `false` 变成 `true`，`result_ref` 和 `recorded_at` 不变。按[接口约定](INTERFACE_PROFILE.md#3-资源限额)，声明长度须为整数。判断存在性时应单独检查是否取得内容，再核对字节数及摘要。

**首次写入和已提交后的重放有不同前提。** 对同一份声明空 Blob 的 append 请求，固定原请求字节、作用域和幂等键。左列结果取自首次成功前，右列取自成功后关闭并重开原库。源码和独立安装各跑一遍，均只有一个版本。

| 传给 `execute` 的 `payloads` | 首次写入 | 原成功请求重放 |
| --- | --- | --- |
| 省略参数或传 `None` | `INVALID_INPUT` | `INVALID_INPUT` |
| 空映射 `{}` | `INVALID_INPUT`，新 Blob 缺少内容 | `COMMITTED`，`replayed=true`，核验库内已有内容 |
| 对应键传入空 `bytearray` 或 `memoryview` | `INVALID_INPUT` | `INVALID_INPUT` |
| 对应键传入 `b"x"` | `INTEGRITY_FAILURE` | `INTEGRITY_FAILURE` |
| 对应键传入 `b""` | `COMMITTED`，`replayed=false` | `COMMITTED`，`replayed=true` |

[输入校验](../src/infra_artifact_ledger/service.py#L333-L380)可能在查历史操作前就拒绝本次调用。此时 `not_committed` 只描述这次尝试，原成功记录仍可查到。按[原操作](../src/infra_artifact_ledger/service.py#L176-L197)核对 `idempotency_record.request_fingerprint`，再比对写入回执的 `result_ref` 和 `recorded_at`，并读回空字节。[重放检查](../src/infra_artifact_ledger/service.py#L493-L523)会校验已存内容。响应丢失时仍应保存并重放完整原输入，不能假定首次写入已成功。

**整库恢复和单文件限额应分别验证。** [快照容量用例](../tests/test_snapshot_resources.py#L318-L380)把 6 个 64 MiB 和 1 个单字节载荷分别写入多个版本。整库已验证载荷为 384 MiB + 1 byte。A1 整包导出返回 `RESOURCE_LIMIT`，同一库在 A2 的独立限额内可创建快照、恢复并逐项读回。此例为合成逻辑验证，文件系统分类由测试替身提供，未验证实际存储设备。单 Blob 仍受 64 MiB 限制。外部清单引用的文件仍由保管方单独恢复。

**单 Blob 边界复核。** 从源码根目录用项目解释器运行。先校验 Blob 记录，再校验实际字节及摘要。若声明长度和实际长度同时超限，只有[记录校验](../src/infra_artifact_ledger/validation.py#L315-L321)先报错，无法说明[载荷检查](../src/infra_artifact_ledger/validation.py#L516-L523)也生效。最后两例分别只改变内容或只改变声明长度，避免两个条件同时失败掩盖漏检。

```python
import hashlib
import sys
from pathlib import Path

src = Path("src").resolve(strict=True)
sys.path.insert(0, str(src))
from infra_artifact_ledger import LedgerError, validation

if Path(validation.__file__).resolve() != src / "infra_artifact_ledger/validation.py":
    raise RuntimeError("Expected the source checkout")

limit = 64 * 1024 * 1024

def check(data, declared, expected, original=None):
    content = data if original is None else original
    digest = dict(algorithm="sha256", value=hashlib.sha256(content).hexdigest())
    blob = dict(blob_ref="blob:sample", byte_length=declared, digest=digest,
                payload_availability="available")
    try:
        validation.check_payload(blob, data)
    except LedgerError as error:
        got = error.code, error.details["location"]
    else:
        got = ("OK", None)
    if got != expected:
        raise RuntimeError((declared, len(data), expected, got))
    print(declared, len(data), got)

check(b"", 0, ("OK", None))
check(b"", False, ("INVALID_INPUT", "blob.byte_length"))
check(b"", 0.0, ("INVALID_INPUT", "blob.byte_length"))
check(bytes(limit - 1), limit - 1, ("OK", None))
check(bytes(limit), limit, ("OK", None))
check(bytes(limit + 1), limit + 1, ("RESOURCE_LIMIT", "blob.byte_length"))
check(bytes(limit + 1), limit, ("RESOURCE_LIMIT", "payload"))
check(b"B", 1, ("INTEGRITY_FAILURE", "payload.blob:sample"), original=b"A")
check(b"A", 2, ("INTEGRITY_FAILURE", "payload.blob:sample"))
```

2026-12-13 在源码 `9067cad10d232067804fb4e7c90b652eee8832a0` 上复核。空内容和整数 0 通过。即使 `False` 和 `0.0` 在 Python 中与 0 等值，作为声明长度也均被拒绝。上限前一字节和等于上限均通过。后两种超限都返回 `RESOURCE_LIMIT`，出错位置不同。等长内容替换、摘要正确但长度不符均返回 `INTEGRITY_FAILURE`。位置仅用于锁定该版本的内部检查路径。显式异常在 Python 优化模式下仍会报告不符。

示例只做内存校验。公共写入、读回、超限后状态不变、复用 Blob 时的闭包总量及导出边界另由 [实际容量测试](../tests/test_resources.py) 在临时合成库中覆盖。外部大文件的保管与恢复仍需应用另验。

## 9. P5 接入验收

以下是接入验收清单。当前库与 CLI 合成报告闭环、实际资源阈值已有执行；最终源提交对应的完整结果和仍未证明事项统一见 [验证记录](A1_VALIDATION.md)，不以本指南存在代替通过。

| 接入验收 | 必须留下的证据 |
|---|---|
| 独立安装 | 实际 wheel、软件/源码版本、LICENSE、独立 venv；无私有 checkout 或模型依赖 |
| 报告完整闭环 | 库和 CLI 各自完成合成报告 create→v1→v2→指定版本读回、bytes 比较及 verify |
| 请求状态与重试 | 原 key 重放、异输入冲突、响应丢失后核对；结果和历史计数符合合同 |
| 库调用与查询边界 | 包根公开导出可调用；execute 参数组合正确；同一 with 后续失败保留此前提交；metadata 查询成功不能掩盖 bytes 损坏 |
| 进程与数据边界 | 原进程结束后新进程读回；新目标不覆盖；输出 JSON、stderr、退出码符合接口 |
| 独立实例交换 | 源库整包导出、目标新库导入；原 ID/时间/版本/bytes 保持，Receipt 增量可解释 |
| 兼容与容量 | Linux/Python 3.11、Python/SQLite 版本、声明上限与内存证据；未验平台明确列出 |
| 可复核操作记录 | 精确提交、命令、退出码和关键输出，其他使用者可按已交付步骤复现 |

跨语言消费者应按 §4 另验其宿主进程接入；CLI 通过本身不证明每种语言的封装均已通过。P5 的独立安装及库/CLI 验收不等于 A3 两类真实消费者接入，也不等于 A4 跨实现替换。阶段范围见 [实施计划](IMPLEMENTATION_PLAN.md)。
