# Artifact Ledger independent B

这是 A4 的独立第二实现，提供 A1 candidate 的 Python 公共入口与 `artifact-ledger` CLI。采用独立的请求验证、指纹、引用关系、导入/重放与事务实现；只使用 Python 标准库及 SQLite，不导入或委托仓库根实现 A。

**当前仍为实验实现；A4 在声明的 A1 candidate 范围及所列环境内验收完成。** GX10 / Linux aarch64 / Python 3.12.3 的既有矩阵与 PRO6000 / Linux x86_64 / Python 3.11.15 的实际独立安装运行分别留证，见[验收与边界](../../docs/DEVELOPMENT.md#a4-python-311-实际安装验收与阶段对账2026-10-30)。它不提供 A2 snapshot/NAS/recovery，不能据此替换使用 A2 的业务安装；完整生产资格仍未取得。

## 独立安装

A 与 B 提供同名 Python 模块和 CLI，**必须使用不同虚拟环境**。已有对应项目/验收环境时优先复用，先核对其实际安装来源。下面命令仅用于首次建立独立 B 安装，不是每轮验收的前置步骤；不把 B 装入原 A 业务环境：

```sh
python3 -m venv /tmp/ledger-b-build
/tmp/ledger-b-build/bin/python -m pip install setuptools==84.0.0 wheel==0.48.0
/tmp/ledger-b-build/bin/python -m pip wheel --no-build-isolation --no-deps \
  ./implementations/independent_b --wheel-dir /tmp/ledger-b-wheels
python3 -m venv /tmp/ledger-b-runtime
/tmp/ledger-b-runtime/bin/python -m pip install --no-index --no-deps \
  /tmp/ledger-b-wheels/infra_artifact_ledger_b-0.1.0a1-py3-none-any.whl
```

Python 包根公开 `initialize`、`open`、`LedgerError`；命令、字段、限额和错误语义使用[公共合同](../../docs/INTERFACE_PROFILE.md)。`initialize` 只创建新目标。B 的数据库有独立格式标记、对象表及幂等表，不能直接打开 A 的数据库；两者之间只交换完整 portable package + descriptor。运行时不依赖本 README 或仓库目录。

初始化前和发布前，B 都会检查目标及其 `-journal`、`-wal`、`-shm` 文件。任一名称已占用时会拒绝发布，保留现场。请在受控的本地目录内使用，避免在初始化或使用时手动替换数据库和日志。初始化和 CLI 文件输出均需要可访问的 Linux `/proc/self/fd`，目标目录须支持硬链接和目录同步。B 通过已持有的文件描述符在核对过的目录内发布，失败后不按暂存路径重试。B 按创建时的设备号和 inode 核对暂存文件，发布后重开沿用这一身份。发现暂存路径被替换时，会保留该处文件并报告失败。路径检查、硬链接发布和临时文件清理是分开的系统调用，仍需要受控目录。

B 在打开数据库和初始化后重开时，使用当前 Python 解释器同步启动一次文件头检查。子进程只读前 100 字节，退出后才由调用进程连接 SQLite。这样可以先拒绝其他格式并保留其恢复日志，也避免在调用进程关闭普通文件描述符时释放其他句柄的 SQLite 文件锁。请保留安装包内的 `_header.py`，并允许本地启动该解释器。同一线程内可复用已打开的句柄，减少启动开销。

B 只支持 DELETE 日志模式。打开时和读写事务开始前都核对主文件身份及同名日志目录项，保留并拒绝 `-wal`、`-shm` 和非常规回滚日志。普通单链接 `-journal` 由 SQLite 处理。请勿混入其他库的回滚日志。打开时和每次读写事务内，B 都根据自身建库语句核对持久表、约束、索引、视图及触发器，避免在结构改变后漏写对象或幂等回执。

检查进程启动失败、超时（5 秒）或检测到文件被替换时返回 `IO_ERROR`。若初始化错误带有 `target_published=true`，目标曾经发布，须先核对原路径及文件身份。不要删除文件或直接重建。

读写期间请保持数据库路径固定。不同目录中的硬链接可能指向同一主文件，却使用不同的回滚日志。B 记录调用路径、解析后的目录路径、目录和主文件各自的设备号与 inode，在事务结束前后复核。原目录被换成同名新目录时，即使主文件未变也会拒绝。CLI 成功关闭连接后还会复核一次。若此前操作已失败，则保留原错误。发现路径变化时，已确认的提交或重放返回 `IO_ERROR/committed`，保留原结果身份和记录时间。请先定位原库，再用原幂等身份查询或重放。其他提交状态见[使用指南](../../docs/USAGE.md)。

`read-blob` 和 `export` 会绑定输出目录，拒绝通过目录别名指定同一包和描述文件。检查输出目标前会记录数据库路径、主文件和所在目录的身份。连接 SQLite 前、首次读取前和输出期间都会复核，避免意外使用其他目录的回滚日志。每份输出都在发布前验证，连接关闭后还会经原描述符分块复读。所有输出关闭后，逐一核对路径、文件身份、大小、修改时间和状态变更时间。末次核对只能发现元数据可见的变化。请使用受控本地目录。两个文件独立发布，失败时可能已有输出。应核实已发布文件及遗留的暂存文件，重试使用新路径。

B 的本地对象表中，只有 Blob 行可以持有内容。零字节 Blob 仍要有空的二进制值，SQL `NULL` 表示缺失。校验、导出和写入会核对内容与记录的对应关系。发生不匹配时请保留原库和回执，勿用重放尝试修补。历史和回执查询仍按元数据核对。校验报告中无法识别的 Blob 标识使用 `blob` 作为位置，避免损坏的索引值撑大响应。

## 复现本轮检查

安装态检查从仓库外执行，以 `-I` 隔离源码搜索路径；下面的 `TEST_DIR` 指向本目录的绝对 `tests` 路径：

```sh
/tmp/ledger-b-runtime/bin/python -I -m unittest discover -s "$TEST_DIR" -v
python3 "$TEST_DIR/cross_implementation.py" \
  --a-python "$A_RUNTIME/bin/python" --b-python /tmp/ledger-b-runtime/bin/python \
  --workdir /tmp/ledger-cross-new
/tmp/ledger-b-runtime/bin/python -I "$TEST_DIR/resource_probe.py" \
  --workdir /tmp/ledger-b-resource-new
```

A_RUNTIME 必须是另一个只安装 A wheel 的验收环境。互通检查自行创建新合成库，依次验证 A→B、原 create/append/import 请求重放、B 继续写入、B 新进程读回、B→全新 A；包含空 Artifact、分支/多父历史与历史 Receipt，不读取已有业务数据。两个测试 workdir 必须不存在。容量检查会留下约 320 MiB 的合成数据库并报告实测进程峰值，不连接 NAS，也不降低正式资源上限。

单元检查使用公共调用及独立期望值；少量 SQLite/连接代理访问仅用于明确的故障注入。锁冲突、回滚失败、提交确认丢失、CLI 关闭失败及输出管道断开各有独立断言；这些不等于真实设备断电验收。查询成功仅确认历史提交，实际内容须由 `read_blob` / `verify` 另行核验。

## 实际容量验收

以下为按需补验的显式入口，不纳入普通单元测试自动发现。使用已经核对来源的 A 或 B 环境；`LEDGER_PYTHON` 指向该环境解释器，`LEDGER_IMPLEMENTATION` 为对应的 `a` 或 `b`，`TEST_DIR` 为本目录的绝对 tests 路径，`CAPACITY_RESULTS` 是专用合成输出目录的绝对路径，各个 workdir 必须不存在：

```sh
for axis in descriptor metadata package payload; do
  "$LEDGER_PYTHON" -I -B "$TEST_DIR/transport_resource_probe.py" \
    --implementation "$LEDGER_IMPLEMENTATION" --axis "$axis" \
    --workdir "$CAPACITY_RESULTS/$axis"
done
"$LEDGER_PYTHON" -I -B "$TEST_DIR/json_resource_probe.py" \
  --implementation "$LEDGER_IMPLEMENTATION" --workdir "$CAPACITY_RESULTS/json"
```

每个 transport 轴在独立进程中使用真实上限减一/相等/加一的输入，分别通过公共 API、真实 CLI 校验导入、拒绝后原请求接续、幂等重放和新进程持久核验。JSON 入口覆盖实际文件、完整读取响应及结构限额。脚本不修改限额、不安装软件、不使用业务数据；会保留大体积合成文件、数据库和原始返回，耗时及资源测量见[本轮记录](../../docs/DEVELOPMENT.md#a4-验收对账与实际容量2026-10-30)。已有适用结果继续复用，不要求每次维护重跑。

修改 JSON 验收判定时，可按需运行其受控反例回归；仍使用上方同一安装解释器，不修改安装或业务数据：

```sh
"$LEDGER_PYTHON" -I -B "$TEST_DIR/json_resource_probe_checks.py" -v
```

该入口以临时合成库检查额外写入、重放写入、错误结果引用和 Blob 类型等漏检；不纳入普通单元测试自动发现，也不替代真实容量入口。
