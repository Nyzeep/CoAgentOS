# SysDoctor / CoAgentOS 系统验证与提交报告

> **赛道与评分对齐**：2026 年全国大学生计算机系统能力大赛操作系统设计赛（中西部与华南区域赛）**OS 功能挑战赛道**（截止日期 2026-12-27）。官方评分维度：项目/代码执行展示 **30%**、文档撰写 **20%**、文档与代码工程规范 **20%**、AI 工具说明 **10%**、演示视频 **20%**。  
> **许可证**：源代码采用 **MIT**；文档（含本文与 `docs/`、`README.md`）采用 **CC-BY-SA 4.0**。  
> **模型口径（诚实说明）**：赛题原文限定端侧模型为 **7B/8B**，因此仓库安全默认模型为 **`qwen3-8b-awq`（≤8B 合规）**，同时提供笔记本友好的 **`4B / 2B / 0.8B`** 选项；**`Qwen3.5-9B`** 仅作为非默认可选升级项（标注“需确认赛题原文”）。本文归档的所有真机性能与正确性 benchmark 均在 **Tesla T4 16GB + `Qwen3-8B-GPTQ-Int4`** 环境下实测获得；切换 `Qwen3-8B-AWQ` 或 `Qwen3.5-9B` 后须在目标 GPU 上重跑 `benchmark_parallel.py` 更新数据。

## 1. 系统设计思路与能力总览

SysDoctor 接收一句自然语言故障描述（如“服务从昨晚开始很慢，偶尔 502”），完成一次可审计、可回放的 Linux 多智能体协作巡检：Planner 把问题拆解为资源、磁盘、网络、日志 4 个并行子任务，按 capability 分派给对应 Analyst；Diagnoser 基于硬实体证据图合并跨域根因（开放语义场景回退模型诊断）；Reviewer 调用 Rust `sysprobe guard` 审查命令风险；Reporter 输出带证据引用的 Markdown 报告。

项目同时提供零 Node.js 依赖的图形化工作台 **CoAgentOS Studio v2**（FastAPI + SSE 三栏布局：会话与任务管理、多轮协作流、Unified/Split Diff 与沙盒验证回滚、DAG/Gantt 轨迹对比、独立日志面板与模型/环境设置弹窗）。

| 能力 | 实现方式 | 可复查证据 |
|---|---|---|
| 多角色协作 | 8 类角色：Planner、Resource/Storage/Network/Log Analyst、Diagnoser、Reviewer、Reporter | `runs/sysdoctor-live-bench/parallel1.jsonl`；`runs/offline-demo/trace.md` |
| 并行巡检 | `t_resource`、`t_disk`、`t_network`、`t_log` 在同一波次并发执行 | benchmark 中 parallel 峰值并发均为 4 |
| 按能力分派 | Planner 生成 capability，DAG/Bus 记录 `assign` 事件并路由到对应 Analyst | trace 中 `assign` 事件 |
| 双向消息 | 单轮完整运行出现 8 组请求-响应对（含控制面 `approve` 交接与业务面 `task` 委派） | `trace_eval.py` 区分 `control_msgs` 与 `semantic_msgs` |
| 依赖约束 | Analyst 波次结束后启动 Diagnoser；Reviewer/Reporter 依次依赖上游 | `sysdoctor/sysdoctor_core/dag.py`；`check_requirements.py` |
| 并发收益（T4 归档） | 实时探针 2.38s → 1.16s；固定回放 1.12s → 0.53s（`0.5347s`） | `runs/sysdoctor-live-direct/benchmark.md`；`runs/sysdoctor-live-bench/benchmark.md` |
| 结果可审计 | 6/6 轮通过证据审计，关键证据覆盖率 100% | `runs/sysdoctor-live-bench/benchmark.json` 及各轮 board/result |

## 2. 功能、性能与创新点测试分析

故障通过 `sysdoctor/scenarios/composed_fault.py` 在 Linux 用户态真实注入（CPU 忙循环、CLOSE_WAIT 连接积压、ext4 loop 挂载写满、持续错误日志）。保留两组独立口径：

- **实时探针模式**：每次重新采集主机状态，最接近现场部署；
- **固定回放模式**：将 `runs/live-fixture/` 同一份证据输入串行和并行，严格控制输入漂移。

每轮必须覆盖 4 类关键证据：`proc:29221`（实时）/ `proc:9005`（回放）、`disk:/tmp/sysdoctor-composed-fault/mnt`、`port:18080`、`log:t1`。

| 测量口径（Qwen3-8B-GPTQ-Int4, T4 16GB） | multi-agent 串行 | multi-agent 并行 | 加速比 | 总时间减少 | 正确轮次 |
|---|---:|---:|---:|---:|---:|
| 实时探针，日志窗口 5m | 2.38s | 1.16s | **2.05x** | **51.3%** | 6/6 |
| 固定证据回放 | 1.12s | 0.53s | **2.09x** | **52.2%** | 6/6 |

> 注：以上数据来自迁移前的 `Qwen3-8B-GPTQ-Int4` 归档（`runs/sysdoctor-live-bench/benchmark.json` 精确均值 `1118.68ms / 534.72ms`）。本轮升级后的 `benchmark_parallel.py` 已强制写入完整溯源头（`git_sha`、`dirty`、`model`、`gpu`、`vllm_version`、环境变量、阶段执行模式、真实/估算 token）、支持 `--warmup`、报告中位数/标准差/min/max/P95/配对加速比，并仅在 `meets_20pct && correct_rate == 1.0 && all_runs_ok` 时退出码为 0。

### 2.1 多场景正确性矩阵

`runs/scenario-matrix/matrix.md` 保留 5 场景回放测试（组合故障、CPU+日志、磁盘+日志、网络+日志、健康负对照），当前 **5/5 正确**。健康负对照验证：无异常时系统返回 `healthy=True` 与空根因，不编造故障或命令。本轮已更新 `run_scenario_matrix.py`，从 `log.json` 推导**全部**异常日志模板（不再只取 `[:1]`）。

### 2.2 正确性审计检查项（原 9 项 + 本轮加固）

`sysdoctor/eval/verify_correctness.py` 采用全确定性规则（无模型裁判），覆盖原始 **9 项核心检查**与本轮新增的**完整性/审查执行加固**：

1. 端到端 `job` 状态为 `ok`（关键链 Diagnoser/Reviewer/Reporter 均成功）；
2. 端到端结果完整（`partial=False`，除非显式传 `--allow-partial`）； *(本轮新增)*
3. 至少形成 1 个根因；
4. 根因至少引用 1 条上游 finding；
5. 所有根因引用均指向真实存在的上游 finding；
6. 覆盖所有指定的 finding 引用（`task#index`）；
7. 覆盖所有场景关键证据 ID；
8. 所有 finding 证据 ID 均来自探针 `evidence_map`；
9. 所有建议命令都回指有效根因；
10. 审查任务 `t_review` 已实际执行完成； *(本轮新增)*
11. 任何 `risk == "deny"` 或被 Reviewer 剔除的命令均未进入最终建议。 *(强化)*

此外，脚本对与场景预期证据无关的多余根因输出 `[WARN]`（传 `--strict-precision` 可升级为硬失败）。`trace_eval.py` 额外校验子任务终态 `state == "done"`，并区分确定性控制消息 `control_msgs` 与业务语义消息 `semantic_msgs`。

## 3. 关键创新与架构设计

1. **AIOS 内核自适应调度修补**：将上游 `fifo_scheduler.py` 1.0s 默认批窗口缩短至 `0.02`s（可由 `AIOS_LLM_BATCH_INTERVAL` 配置）并将批执行移入线程池，消除队头阻塞与线程永久挂起风险；
2. **capability 路由与 DAG 依赖调度**：Planner 声明子任务依赖，独立节点并发、汇合节点等待，`trace.jsonl` 完整记录 `assign/task_start/task_end/msg`；
3. **Rust 只读探针与安全守卫（`sysprobe-rs`）**：稳定证据 ID、日志模板压缩、脱敏、录制/回放与 `guard --batch` 单次子进程批量命令分级（fail-closed，拒绝危险 shell 元字符与敏感路径）；
4. **硬实体证据图 + 证据白名单**：通过 Union-Find 确定性合并共享 `pid/unit/port` 及异常挂载内路径（排除 `/` 防止误合并），降低 8B 小模型幻觉并消除无关噪音误归因；
5. **Studio v2 沙盒闭环与上下文压缩**：建议补丁仅可写入 `.coagent/sandbox/`，支持静态验证（`bash -n`/`py_compile`/`yaml.safe_load`/`json.loads`）与一键原子回滚，多轮追问采用确定性索引压缩避免端侧小模型上下文溢出。

## 4. 与同类项目的对比

| 维度 | Single-Agent 直接诊断 | 传统监控告警（如 Prometheus/Alertmanager） | 上游 AIOS 示例 Agent | OWL 类通用多智能体框架 | **CoAgentOS / SysDoctor** |
|---|---|---|---|---|---|
| 端侧 ≤8B 适配 | 差：`full` 原始输出达 **13,509 / 8,192 tokens** 直接超限；`anomalies` 压缩版仍 3/3 漏掉 `log:t1` | 不依赖 LLM | 仅基础调用示例 | 偏重 GPT-4 级强模型 | **领域拆分 + 模板压缩 + 硬实体图，8B 正确率 6/6** |
| 跨域根因归纳 | 易遗漏或拆碎关联证据 | 仅单指标阈值告警 | 无运维诊断模型 | 需自行设计工具与验证 | **Union-Find 确定性跨域合并 + 观察项分层** |
| 命令安全性 | 无独立审查 | 无建议命令 | 无安全守卫 | 依赖提示词约束 | **Rust `sysprobe guard` + fail-closed + 沙盒验证/回滚** |
| 并行与可审计性 | 单上下文串行 | 并行规则求值，无 LLM trace | 基础内核队列 | 偏对话日志 | **DAG 4 路并行 + JSONL trace + SVG 甘特 + 确定性审计** |
| 复现难度 | 高（依赖实时主机） | 需搭监控栈 | 低 | 依赖云端 API | **自带 `record/replay` 真实故障回放 + `self_test.py` 打包即测** |

> **Single-Agent 对照口径说明**（详见 `runs/sysdoctor-live-single/single-vs-multi.md`）：`single full` 视图因 8192 token 上限无法进入模型；`single anomalies` 视图已复用 sysprobe 异常索引压缩（与领域 Analyst 输入压缩一致），平均耗时 6.49s（慢于 multi 并行 0.53s）且 3/3 轮遗漏 `log:t1`（覆盖率 75%、正确率 0%）。本结果反映的是 8B 端侧上下文上限与单上下文多任务归因的实测风险，并非断言“单智能体理论上绝对不可行”。

## 5. 遇到的问题与解决方案

| 问题 | 根因 | 解决方案 |
|---|---|---|
| 上游 AIOS 并发诊断延迟高、偶尔挂死 | `fifo_scheduler.py` 1s 批窗口；异常路径未唤醒 `event`；`stop()` 未清理待执行批；`tool/manager.py` 管道死锁 | 缩短批窗口至 20ms + 线程池异步执行；所有终态路径加原子守卫并唤醒等待线程；修复 `manager.py` early return 与管道缓冲 |
| 8B 模型长上下文超限或漏掉关键证据 | 原始 4 域探针 JSON 达 13,509 tokens；单上下文同时分析 4 域与建议易漏 `log:t1` | Rust 探针模板压缩 + 按领域拆分为 4 个 Analyst 并行 + 剔除冗余键 + 硬实体图兜底 |
| 日志隐私泄漏与命令守卫绕过风险 | 旧 `log.rs` 在脱敏前生成模板 key；旧 `guard.rs` 未拒绝部分 shell 元字符与敏感路径 | 模板化前强制脱敏并扩展规则；`guard.rs` 白名单化 `safe` 并拒绝危险元字符，增加 `guard --batch` |
| 模型下载断点续传误报与配置文件注入 | HTTP 200 忽略 Range 导致字节双计；`model_catalog.json` 曾把量化项回退映射到 BF16；YAML 字符串未转义 | 修正字节统计与 SHA-256 校验（`--verify`）；严格拆分源/仓库字段；`render_aios_config` 改用安全 YAML 转义 |
| Studio 多会话并发污染与 API Key 泄露风险 | 全局 `llm.KERNEL` / `chat_json` 补丁在并发下串扰；`/api/probe` 向任意 URL 附带已存密钥 | 改为 `ContextVar` 隔离运行时配置与 `replay_context`；`/api/probe` 严格校对 `(scheme, host, port)` 并支持 `COAGENT_TOKEN` 鉴权 |
| 环境差异（Windows 无 GPU / 缺 Rust / Python 3.12 不兼容） | AIOS/Cerebrum 仅支持 3.10/3.11；`uv venv` 默认缺 `pip` | `setup_env.py` 锁定 3.10/3.11 并自动装 `pip`；区分离线模拟（显式标注 `simulated: true`）与真机 benchmark；提供 `Start-CoAgentOS.cmd` 与 `self_test.py` |

## 6. 演示与复现材料导航

- 演示视频（百度网盘）：**待上传后填写分享链接**（脚本见 `docs/DEMO_SCRIPT.md`）
- 同事快速试用手册：`docs/QUICKSTART_TESTER.md`
- 实时探针正式 benchmark：`runs/sysdoctor-live-direct/`
- 固定回放严格对照：`runs/sysdoctor-live-bench/`
- single-agent 双基线对照：`runs/sysdoctor-live-single/`
- 多场景正确性矩阵与回放输入：`runs/scenario-matrix/`、`runs/scenario-fixtures/`
- 无 GPU 离线演示：`runs/offline-demo/`
- AI 工具使用说明：`docs/AI-USAGE.md`
- 第三方代码与开源合规说明：`docs/THIRD_PARTY_NOTICES.md`
- 接口契约与实现说明：`docs/INTERFACE.md`、`docs/IMPLEMENTATION.md`

## 7. 开源合规与已知边界

- **许可证**：根项目代码采用 MIT；文档采用 **CC-BY-SA 4.0**；vendored `AIOS/` 与 `Cerebrum/` 修改清单与许可证现状见 `docs/THIRD_PARTY_NOTICES.md`。
- **Hive 目录说明**：`hive/` 是面向多副本路由（目前实现为确定性 argmax，P2C 为目标设计）、准入与网关压测的独立研究模块，**不是** SysDoctor 赛题演示的必需运行路径。
- **已知边界**：
  1. 归档真机 benchmark 为 `Qwen3-8B-GPTQ-Int4`（T4 16GB）实测；切换 `Qwen3-8B-AWQ` 或 `Qwen3.5-9B` 后须重跑验证（T4 SM75 上 Qwen3.5 GDN 内核兼容性亦待实卡验证）；
  2. 多场景矩阵当前均为用户态注入场景，真实生产故障覆盖仍有限；
  3. 开放语义（无硬实体共享）场景仍受 8B 小模型推理能力限制；
  4. 本轮 `sysprobe-rs` 安全加固在无 `cargo` 的 Windows 开发机上尚未完成编译/测试，须在 Linux 主机或 CI 执行 `cargo fmt --check`、`cargo clippy`、`cargo test` 与 `cargo build --release --locked`；
  5. 演示视频链接与 `docs/AI-USAGE.md` 最终人工签字比例须由参赛队提交前补齐。
