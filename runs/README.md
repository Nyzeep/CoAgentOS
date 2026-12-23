# `runs/` 实验证据与回归矩阵索引

本目录保存可复查的运行证据、回放输入与自动化矩阵输出。**请勿篡改任何已归档的原始 `.jsonl` / `.json` 文件**。

| 目录 | 模型 / 模式 | 录制或执行时间 | 用途与关键结论 | 状态 |
|---|---|---|---|---|
| `sysdoctor-live-direct/` | `Qwen3-8B-GPTQ-Int4` · Tesla T4 16GB（实时探针） | 2026-12（归档） | 实时采集正式串/并行 benchmark：2.38s → 1.16s（**2.05x**，减少 **51.3%**），正确率 **6/6**；含 `serial-vs-parallel.svg` | 历史 T4 归档（待新模型复测） |
| `sysdoctor-live-bench/` | `Qwen3-8B-GPTQ-Int4` · Tesla T4 16GB（固定回放） | 2026-12（归档） | 严格控制变量对照（输入 `live-fixture/`）：1.12s → 0.53s（**2.09x**，减少 **52.2%**），正确率 **6/6** | 历史 T4 归档（待新模型复测） |
| `sysdoctor-live-single/` | `Qwen3-8B-GPTQ-Int4` · Tesla T4 16GB（Single 对照） | 2026-12（归档） | `full` 上下文超限（13,509 / 8,192 tokens）；`anomalies` 压缩版平均 6.49s 且 3/3 漏掉 `log:t1`（覆盖率 75%） | 历史 T4 归档 |
| `scenario-matrix/` | `Qwen3-8B-GPTQ-Int4` · Tesla T4 16GB（多场景矩阵） | 2026-12（归档） | 5 场景回放（组合/CPU+日志/磁盘+日志/网络+日志/健康负对照）：**5/5 PASS** | 历史 T4 归档 |
| `live-fixture/` | `sysprobe record` 真实故障回放输入 | 2026-12（归档） | 供 `sysdoctor-live-bench` 与 `sysdoctor-live-single` 复用的 Linux 用户态组合故障证据 | 冻结回放输入 |
| `scenario-fixtures/` | `record_fault_matrix.py` 4 场景回放输入 | 2026-12（归档） | `resource-log` / `disk-log` / `network-log` / `normal` 四类真实录制回放输入 | 冻结回放输入 |
| `offline-demo/` | 离线回放 + 假模型 | 2026-12 | 无 GPU 协作链路冒烟（**非真实模型性能**）；验证 8 角色 DAG、并发 4 与正确性审计 | 离线链路验证 |
| `sysdoctor-final/` | 历史阶段性剖析 | 2026-12（归档） | 早期分阶段性能拆解与优化依据（`performance.md`） | 历史分析记录 |
| `m0/` | M0 推理压测 | 2026-12-07（归档） | Hive 压测器在 T4 上采集的原始 `c*.json` / `c*.md` 与 `analysis.md` | 历史研究基线 |
| [`guardrail-matrix/`](guardrail-matrix/matrix.md) | 确定性自动化（无 GPU） | 2026-12-23 | **29/29 PASS（100%）**：命令守卫对抗 12/12、敏感文件与穿越 10/10、多智能体故障注入与 Saga 闭环 7/7（注：本机无 Linux `sysprobe`，记录 Python 严格回退实测） | **本轮实测最新** |
| [`context-bench/`](context-bench/summary.md) | 确定性离线微基准（无 GPU） | 2026-12-23 | `pack_context` 末尾异常召回率 **100%**（旧版 `1200/2000/3500` 均为 **0%**）；`live-fixture/log.json` 省 **87.1%**；共享 KV 前缀 **69.8%–73.1%**（LCP 880B）；轨迹压缩省 **84.8%** | **Round 4 实测最新** |
