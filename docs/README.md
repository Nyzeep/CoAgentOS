# CoAgentOS / SysDoctor 文档导航

> 本目录下所有文档均遵循大赛章程要求，采用 **CC-BY-SA 4.0** 协议；项目源代码采用 **MIT** 协议。

## 一、正式提交与评审核心文档（`docs/` 根层）

| 文档 | 对应评审维度 / 作用 | 状态 |
|---|---|---|
| [SUBMISSION.md](SUBMISSION.md) | 系统验证与提交主报告（架构、测试分析、同类对比、问题与解法、合规边界） | 已更新 |
| [CoAgentOS-设计文档.pdf](CoAgentOS-设计文档.pdf) | 可打印 A4 技术设计文档（由 `scripts/build_defense_assets.py` 生成） | 待 `@packager` 生成 |
| [defense_ppt.pptx](defense_ppt.pptx) | 16:9 答辩演示文稿（由 `scripts/build_defense_assets.py` 生成） | 待 `@packager` 生成 |
| [QUICKSTART_TESTER.md](QUICKSTART_TESTER.md) | 同事 / 评审老师 1 页快速试用手册（双击启动、选模型、`self_test.py`） | 已更新 |
| [COLLEAGUE_TEST_GUIDE.md](COLLEAGUE_TEST_GUIDE.md) | Linux 真机测试与问题修复手册（RTX 3050 / 云 GPU / `sysprobe-rs` / 协作规范） | 新增 |
| [IMPLEMENTATION.md](IMPLEMENTATION.md) | 当前已实现系统说明（代码导读入口） | 已更新 |
| [INTERFACE.md](INTERFACE.md) | `sysprobe-rs` ↔ Python 冻结接口契约 v0（含 `guard --batch`、`new_syn_recv`） | 已更新 |
| [DEMO_SCRIPT.md](DEMO_SCRIPT.md) | 约 4 分钟演示视频录制脚本（百度网盘链接见根 README） | 已更新 |
| [AI-USAGE.md](AI-USAGE.md) | AI 工具使用说明（10% 评分项：工具/版本/阶段/提示词/占比/人工核验） | 已更新 |
| [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) | 第三方代码与开源合规说明（含 13 个上游修改文件清单与许可证扫描指令） | 已更新 |
| [licenses/AGI-RESEARCH-MIT.txt](licenses/AGI-RESEARCH-MIT.txt) | AIOS / Cerebrum 上游 MIT 许可证归档 Notice | 已归档 |

## 二、调研、早期设计与优化归档（`docs/research/`）

| 文档 | 说明 |
|---|---|
| [research/SysDoctor.md](research/SysDoctor.md) | 早期全案设计与代码骨架推演（历史方案参考） |
| [research/OPTIMIZATION-2026-12.md](research/OPTIMIZATION-2026-12.md) | 2026-12 分支整合、文献调研与瓶颈剖析记录 |
| [research/Cluster-OS-Research-2026-12.md](research/Cluster-OS-Research-2026-12.md) | 多智能体集群 OS（Hive）调研与架构提案 |
| [research/M0-Baseline.md](research/M0-Baseline.md) | M0 推理压测基线手册与指标口径 |
| [research/技术方案讨论纪要-2026-10-27.md](research/技术方案讨论纪要-2026-10-27.md) | 早期技术选型与赛题约束讨论纪要 |

## 三、开发协作文档（`doc/`）

- 见 [`../doc/README.md`](../doc/README.md)（含交接、编码约定与历史笔记归档 `doc/archive/`）。
- 实验输出与回归证据索引见 [`../runs/README.md`](../runs/README.md)（含 `guardrail-matrix/` 与 `context-bench/`）。
- Round 4 新增离线评测工具：`sysdoctor/eval/bench_context_engineering.py`、`sysdoctor/eval/prefix_cache_probe.py`。
