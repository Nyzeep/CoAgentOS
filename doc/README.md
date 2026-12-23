# doc/ —— 开发协作文档

这个目录不属于比赛交付物，只服务于开发过程。
新环境（换了机器、换了 AI 助手、隔了两周回来）先读这里，不用再重新解释需求。

## 文件索引

| 文件 | 作用 | 什么时候读 |
|---|---|---|
| `README.md` | 索引 + 30 秒上手 | 每次开始工作 |
| `HANDOFF.md` | 进度交接：做完什么、没做什么、下一步做什么 | 接手前必读 |
| `archive/HANDOFF-2026-11-22.md` | 上一次会话的归档记录：仓库状态、新增文件、下次起点 | 隔了几天回来先读它 |
| `archive/HANDOFF-2026-12-07.md` | 本次会话：集群 OS 调研、hive 新增内容、同事接手第一小时 | **交接给同事时先读它** |
| `CONVENTIONS.md` | 硬约束：注释规范、代码规范、分支规范、协作规范 | 写任何代码前必读 |
| `AGENT-BRIEF.md` | 给 AI 编程助手的预开发指令 | 每次给 AI 派活前，让它先读 |

## 30 秒上手

```bash
# 1. 恢复环境（首次或依赖变化时）
cd /workspace && uv sync

# 2. 确认包能导入
uv run python -c "from sysdoctor_core.schemas import Plan; print('ok')"

# 3. 跑一遍自检（不依赖内核、不依赖 Rust 二进制）
uv run python -m pytest sysdoctor/tests -q

# 4. 跑集群内核与压测工具的测试（同样离线）
uv run python -m pytest hive/tests -q

# 5. 模型链路体检：拿到端点地址后先跑它，再动代码
uv run python sysdoctor/eval/check_llm_chain.py \
  --base-url "$LLM_BASE_URL" --api-key "$LLM_API_KEY" --model "$LLM_MODEL"
```

## 项目一句话

CoAgentOS 是比赛项目 **SysDoctor** 的代码仓库：用 AIOS 内核调度多个智能体，
对 Linux 主机做智能巡检与故障诊断。Rust 写只读探针（sysprobe），
Python 写全部智能体。

## 目录职责

```
/workspace
├── AIOS/            AIOS 内核（上游代码，尽量不改）
├── Cerebrum/        Agent SDK（上游代码，尽量不改）
├── sysprobe-rs/     Rust 探针（队友负责）
├── sysdoctor/       应用层：Linux 巡检诊断（第一个 workload）
├── hive/            集群 OS：资源内核 + 压测工具（新方向）
└── doc/             本文档
```

## 相关设计文档（不在本目录，但必读）

| 文档 | 内容 |
|---|---|
| `docs/research/SysDoctor.md` | 全案设计书，13 章。第 6~8 章是可直接参考的代码骨架 |
| `docs/INTERFACE.md` | sysprobe 的 Rust ↔ Python 接口契约，字段以它为准 |
| `docs/research/技术方案讨论纪要-2026-10-27.md` | 早期决策记录，解释"为什么这么选" |
| `docs/research/Cluster-OS-Research-2026-12.md` | 多智能体集群 OS 调研 + Hive 架构提案 |
| `docs/research/M0-Baseline.md` | M0 基线测量手册：压测命令、指标口径、结果判读 |
