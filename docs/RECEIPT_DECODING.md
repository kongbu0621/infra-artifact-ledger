# 连续回执查询的文本解码

2026-12-29。基于 [#22 的实现和测试](OPERATION_READS.md)，基线 `e37d67ae2ee85b23ca0ce593e9fa5e864a13dd45`，运行提交 `65f59c0ab6f4cbcf8c717de35232e563eacca309`。只改实现 A 的 [SQLite 元数据逐行比对](../src/infra_artifact_ledger/sqlite_store.py)。公开方法、版本、数据库格式、写入、独立实现和部署都保持。

## 为什么保留两次读取

每次 `get_operation` 仍有独立的读事务、格式和位置检查。前一张回执返回后，另一进程可能提交。若把下一张回执提前取出，调用者在两次读取之间提交的变动就要等后续查询才能发现。这里保留原时序。原有的每行检查点、重验两表所有值与总行数、变化时完整核验，以及单个连接的采样上限都不变。

这个连接只由创建线程使用。只在比对期间把默认的 Python 文本回调换成 `bytes.decode`，逐单元格执行相同的严格 UTF-8 解码。SQLite BLOB 仍是 bytes。非法编码在这段比对内映射为原来的 `INTEGRITY_FAILURE`。退出、首个差异、SQL 失败和中断都在 finally 中恢复原回调。其他解码器保持原样。没有新增跨事务缓存。

## 实测与限制

在本机 Linux、Python 3.12.3，两个隔离安装交替读取同一合成库，每轮新开一条连接查 256 张成功回执。对照每一项的完整响应和前后数据库字节，计时包括打开和关闭连接，不含启动 Python 与比对结果。六次依次为毫秒，其他隔离测试有并行。

| 离线安装 | 1 | 2 | 3 | 4 | 5 | 6 | 中位 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 基线 | 245.62 | 226.55 | 233.40 | 233.17 | 234.57 | 227.01 | 233.29 |
| 候选 | 199.69 | 200.16 | 219.92 | 210.15 | 213.70 | 199.69 | 205.15 |

这组任务的中位时间缩短约 12%。仍须随库内行数逐项检查。未覆盖 Python 3.11、其他机器、生产负载和实际人工时间。

- 候选源码和安装的原 555 项各通过 534 项，21 项按原条件未执行。安装另按原条件运行 A1 八项、JSON 响应一项、A2 十一项和 tmpfs 拒绝一项，逐项比对这 21 个方法名。资源测试的逻辑边界不用于推断实际存储环境。
- [新增五项](../tests/test_receipt_decoding.py)和原十项连续读取在两种来源各通过。覆盖两表的非法编码、相同字节不同 SQL 类型、有内嵌零字节和组合字符的身份、首尾行中断、差异重验及恢复原解码器。上述十项与原组重叠。
- 旧包准确检出一处未使用新解码入口。[三个错误实现](../tests/check_decoding_controls.py)在两种来源各检出六处异常分类、一处未恢复、一处忽略差异。新增测试首轮反例中，首项失败遗留损坏行，影响后面七个子例。现在每项均在 finally 中恢复并重读正常值，未合并计数。
- 两次构建一致。核对归档 RECORD 和 19 个源码及安装文件。src 和 tests 下 76 个 Python 文件以优化级别 0、1、2 编译通过。

## 复跑

在仓库根目录，使用 pyproject 指定的构建工具和两个新的空环境。BUILD_PY、OLD、NEW 为相应的 Python 绝对路径。下方本地版本后缀只用于识别这两份离线包。先准备构建目录，两个环境分别只装对应版本。

```bash
set -euo pipefail
umask 077
folder=$(mktemp -d)
for rev in 5b11573d8e24ce4d33eda7be29ad43f13d9f716e 65f59c0ab6f4cbcf8c717de35232e563eacca309; do
  mkdir "$folder/$rev"
  git archive "$rev" | tar -x -C "$folder/$rev"
  (cd "$folder/$rev"
   SOURCE_DATE_EPOCH=1797743581 "$BUILD_PY" -IB -c 'from setuptools import setup;setup()' egg_info --tag-build "+g${rev:0:12}" bdist_wheel --dist-dir "$folder")
done
(cd "$folder"
 sha256sum -c <<'SUMS'
9b579b3ac390c1b1f769084e310e48a6372b8b38586ed65c3c408f46e452f6fe  infra_artifact_ledger-0.2.0a1+g5b11573d8e24-py3-none-any.whl
86dc57c83ee26d6683975cf94a41836f952510a0320d22fad24fbe0dd0547c3c  infra_artifact_ledger-0.2.0a1+g65f59c0ab6f4-py3-none-any.whl
SUMS
)
"$OLD" -IB -m pip --isolated install --no-index --no-deps "$folder"/*+g5b11573d8e24-*.whl
"$NEW" -IB -m pip --isolated install --no-index --no-deps "$folder"/*+g65f59c0ab6f4-*.whl
for p in "$PWD/src:$PWD/tests" "$PWD/tests"; do
  PYTHONPATH="$p" "$NEW" -PB -m unittest discover -s tests -v
  PYTHONPATH="$p" "$NEW" -PB tests/check_decoding_controls.py
done
export PYTHONPATH="$PWD/tests"
"$NEW" -PB tests/benchmark_receipt_decoding.py "$OLD" "$NEW"
"$NEW" -PB tests/test_resources.py -v
"$NEW" -PB tests/test_response_boundaries.py -v
A2_RESOURCE_TESTS=1 "$NEW" -PB -m unittest test_snapshot_resources test_snapshot_semantic_resources -v
TMPDIR=/dev/shm "$NEW" -PB -m unittest test_snapshot_recovery.SnapshotRecoveryTests.test_real_default_classification_rejects_unsupported_sandbox_filesystem -v
```

[同库交替计时工具](../tests/benchmark_receipt_decoding.py)要求解释器实际加载指定来源的模块。若需单独检查旧版，指定原解释器运行 `-PB -m unittest test_receipt_decoding -v`，预期仅解码入口检查失败。
