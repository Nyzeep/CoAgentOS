# AI 工具使用说明

> 本文档依据 2026 年全国大学生计算机系统能力大赛操作系统设计赛（OS 功能挑战赛道）章程 §8.1–8.4 与评审细则（AI 工具说明占 10%）整理。  
> **许可证说明**：本文档及 `docs/` 下项目文档采用 **CC-BY-SA 4.0** 协议；源代码采用 **MIT** 协议。  
> **重要声明**：表中比例不是按行数计算的精确统计，而是参赛队在提交前对**最终保留内容**的估算；提交前须由全部队员共同复核、签字确认并承担相应责任。

## 1. 使用的工具与版本

| 工具 | 版本/型号 | 使用阶段与模块 | 主要用途 |
|---|---|---|---|
| Devin | Cognition AI 云端编程代理（2026-12 前开发期） | `sysdoctor/`、`hive/`、评测与文档初稿 | 读代码、排查 bug、起草实现、运行测试、整理性能实验 |
| Antigravity（多代理协同开发环境） | Gemini 系列协作代理（2026-12 迭代与加固期） | `scripts/`、`sysdoctor/sysdoctor_core/studio/`（含 Studio v2 前端）、`sysdoctor/eval/`、`sysprobe-rs/` 安全审查、文档一致性校对 | 环境脚本修复、Studio v2 重构与安全加固、打包/自检脚本、文档漂移修正 |
| 本地/云端 Qwen 系列模型 | 历史验证：`Qwen3-8B-GPTQ-Int4`（vLLM）；新合规默认：`Qwen3-8B-AWQ`；可选轻量化：`Qwen3.5-4B` / `2B` / `0.8B`；可选升级：`Qwen3.5-9B`（需确认赛题原文） | **系统运行时智能体推理**（非开发代写工具） | 供 Planner、Analyst、Diagnoser、Reviewer 等角色输出结构化 JSON 分析 |

> 若队员个人还使用过 ChatGPT、GitHub Copilot、Claude、通义千问、文心一言等辅助工具，提交前请补入上表并填写版本号/日期。

## 2. AI 参与过的具体工作与阶段

1. **需求分析与文献调研**：整理 LLM Compiler、MAST、ACON/AgentDiet、SagaLLM 等文献与本仓库的映射关系，起草设计文档与调研报告初稿；
2. **SysDoctor 核心与评测（`sysdoctor/`）**：证据白名单校验、硬实体证据图、DAG/Bus/trace、串/并行 benchmark 溯源与统计增强、故障回放、多场景矩阵、正确性审计；
3. **Studio v2 工作台（`sysdoctor/sysdoctor_core/studio/`）**：FastAPI + SSE 后端（安全隔离、ContextVar 并发、沙盒验证/回滚、多轮上下文压缩）与零 Node 依赖三栏前端（Design System、Diff 视图、DAG/Gantt SVG、日志面板、设置弹窗）；
4. **环境、下载与打包工具（`scripts/`、启动脚本）**：`model_catalog.json`、`download_model.py`（SHA-256 校验与安全过滤）、`check_env.py`、`setup_env.py`（安全 YAML 渲染）、`package_release.py`、`self_test.py`；
5. **安全审计与文档校对（`sysprobe-rs/`、`docs/`、`README.md`）**：梳理 `guard.rs` / `log.rs` / `record.rs` 安全风险并补充测试、核对文档与代码不一致处。

AI 输出均不直接视为最终成果；方案取舍由队员决定，涉及安全边界、许可证和比赛规则的结论须经人工核验。

## 3. 主要提示词与交互模式

开发过程中采用**约束边界 + 分模块迭代 + 测试驱动复核**的交互模式，而非让 AI “一次生成整个项目”。典型指令示例：

- “模型默认保持赛题合规的 `≤8B`（`qwen3-8b-awq`），同时提供笔记本可跑的 `4B/2B/0.8B` 选项，9B 明确标为需确认赛题原文。”
- “不能让模型编造检查结果，所有根因与建议必须能回到 sysprobe 证据 ID；确定性规则能解决的不要交给小模型猜。”
- “先排查安全风险（SSRF API key 泄露、命令注入、日志脱敏、路径穿越），再做 UI 体验升级。”
- “所有性能与验证数字必须忠实反映实际运行结果；本机无 Rust/无 GPU 时明确标记未执行项，不得编造实测数据。”
- “代码保持清晰中文/英文 docstring 与必要工程注释，不删减解释性注释。”

## 4. AI 生成与人工参与比例（估算，待队员最终核对）

| 范围 | AI 初稿/修改参与 | 人工设计、核验与 review | 说明 |
|---|---:|---:|---|
| `sysdoctor/`（核心与智能体） | 约 35–55% | 约 45–65% | 含早期 Devin 协助与本轮评估加固 |
| `sysdoctor/sysdoctor_core/studio/`（Studio v2） | 约 55–75% | 约 25–45% | **待队员完成人工 UI/安全复测** |
| `scripts/` 与启动脚本 | 约 50–70% | 约 30–50% | **待队员在目标 Windows/Linux 实机复核** |
| `sysprobe-rs/` | 约 20–40% | 约 60–80% | 安全加固后须在 Linux 上跑 `cargo test/clippy` |
| `hive/` | 约 10–25% | 约 75–90% | 额外研究路径 |
| `AIOS/`、`Cerebrum/` 局部补丁 | 仅涉及少量补丁 | 每处补丁均需人工核对并保留文件头声明 | 不按 vendored 仓库整体计算 |
| `docs/` 与 `README.md` | 约 35–55% | 约 45–65% | 数据与合规声明须人工逐条复核 |

> [!NOTE]
> 以上比例基于最终保留代码的粗略估算；涉及 2026-12 本轮 AI 协作新增的 `scripts/`、`studio/` 与 `sysprobe-rs/` 加固部分，**提交前务必由参赛队员本人完成人工代码 review、实机测试与最终比例签字确认**。

## 5. 人工 review 与复现验证流程

提交前队员至少应人工核对并能独立讲解以下核心模块：

- `sysdoctor_core/dag.py` 与 `bus.py`：依赖拓扑、并发限制、线程锁与 trace 事件模型；
- `agents/diagnoser/entry.py`：证据白名单、硬实体证据图（Union-Find）、健康负对照判定；
- `sysdoctor_core/studio/server.py` 与 `diff_engine.py`：鉴权/SSRF 防护、沙盒写入边界与回滚；
- `scripts/download_model.py` 与 `setup_env.py`：SHA-256 校验、路径防穿越、YAML 安全渲染；
- `sysprobe-rs/src/guard.rs` 与 `log.rs`：shell 元字符拒绝、日志脱敏与模板压缩；
- `AIOS/aios/scheduler/fifo_scheduler.py`：批窗口缩短与异步批线程池。

自动化验证与证据约束：

1. **单元测试与自检**：`pytest sysdoctor/tests hive/tests -q`、`scripts/self_test.py`、`cargo test`（Linux）；
2. **证据约束**：所有 finding/根因/动作须引用真实探针 `evidence_map`，编造 ID 被过滤；
3. **确定性校验**：风险判定、关键数字、跨域实体合并由代码生成/核验；
4. **可溯源实验**：`benchmark_parallel.py` 记录 `git_sha`、GPU、模型、环境变量、`warmup`、中位数/P95/配对加速比，且仅在达标 + 100% 正确 + 全部成功时返回 0。
