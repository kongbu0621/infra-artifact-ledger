# 同一连接上的连续操作回执读取

基于 `80df88249b065a72c729469272e45766f20630e9`，运行实现及用例固定为
`5b11573d8e24ce4d33eda7be29ad43f13d9f716e`。范围是 A1 实现 A 的
`get_operation`。版本、公开接口、表结构、独立实现和快照格式保持。未发布包。

每次调用各自打开读事务，检查位置和格式，查询本次指定的操作。首次完整校验
`records` 和 `operations` 时，保留这两条查询返回的所有列，包括查找列和原始文本。
后续调用只在同一实例内逐行重读，所有列、顺序和总数相同才复用上次的元数据校验。
两组查询分别为三列、五列，行数变化不会错位匹配。顺序变化也会回到完整检查。
每次都重新取结果记录、检查响应限制、结束事务并复核位置，成功后才保留样本。
查无回执仍查验索引。读取 Blob 仍走专用入口。

单个连接最多保留 4096 行、1048576 个文本字符以及容器开销。计数按 Python
字符，不能视为 1 MiB 内存上限。超限或遇到非文本值放弃收集，照常执行完整检查。
执行写请求或关闭时清空样本。不共享连接，不在两次读取之间持有读事务。
多连接、频繁写入和超过上限的集合没有同等的预期收益。读取工作量仍随库内行数增长。

## 本地合成验证

使用 Python 3.12.3、SQLite、独立临时文件。每组创建 128 个对象并各追加一次，
拿到每次写入对应的首份完整回执。每轮新开连接顺序查询 256 次，计时含开关连接，
另核每个响应和文件字节。见 [基准脚本](../tests/benchmark_operation_reads.py)。

| 输入 | 三轮毫秒 |
|---|---|
| 基线安装 | 2396.91 / 2430.26 / 2456.80 |
| 候选源码 | 225.28 / 225.60 / 233.05 |
| 候选安装 | 235.07 / 234.84 / 234.35 |

以基线的提交时间 `1797743581` 为 SOURCE_DATE_EPOCH，使用 pyproject 规定的构建工具。
基线 wheel SHA-256 为 `6414411eab8a84b7b884516ee4ffa85403b4c401f7060e727570d6ff72a8f336`。
候选两次构建相同，为 `5828c6de24295e7cd6dbf032b01c3ad1f2da91f4572d01e133aea8afbd5aeccc`。
已核 RECORD、19 份源码与安装文件。19 个模块和两个检查文件按优化级别 0、1、2 编译。

- 原有发现组在源码和安装各 545 项，524 通过，按条件跳过 21。安装另显式运行
  8 项 A1 容量、1 项响应边界、11 项 A2 资源及 1 项 tmpfs 拒绝检查，均通过。
- [新增十项](../tests/test_operation_metadata.py)在源码和安装分别通过，覆盖同连接及
  跨连接变动、进程间写入、查找列、尾行、类型、Unicode、容量、响应、位置、
  中断及错误清理。首轮测试曾把其他写入者的校验计入读者，现按当前实例计数。
- 基线准确触发三次完整校验与期望一次的差异。把行比较故意改成恒真后，
  两种连接各七项无关行损坏均触发预期的漏报断言，源码和安装各 14 处。
- 同名版本必须结合构建来源和摘要识别。未验证 Python 3.11、其他平台或生产工作负载。

在仓库根目录可用以下命令重跑。隔离安装模式使用已装入对应 wheel 的 Python，
将 PYTHONPATH 改为仅含 tests，确保未引入源码。

```sh
PYTHONPATH=src:tests python3 -PB -m unittest discover -s tests -v
PYTHONPATH=src:tests python3 -PB tests/benchmark_operation_reads.py
PYTHONPATH=src:tests python3 -PB tests/test_resources.py -v
PYTHONPATH=src:tests python3 -PB tests/test_response_boundaries.py -v
A2_RESOURCE_TESTS=1 PYTHONPATH=src:tests python3 -PB -m unittest test_snapshot_resources test_snapshot_semantic_resources -v
TMPDIR=/dev/shm PYTHONPATH=src:tests python3 -PB -m unittest test_snapshot_recovery.SnapshotRecoveryTests.test_real_default_classification_rejects_unsupported_sandbox_filesystem -v
```
