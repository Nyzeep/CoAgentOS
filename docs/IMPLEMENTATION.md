# SysDoctor 实现说明

这份文档描述仓库里**当前已经实现并验证过**的 SysDoctor。`docs/research/SysDoctor.md` 保留了早期方案推演、代码骨架和扩展设想，篇幅较长；如果只想弄清楚系统现在怎么跑、证据怎么闭合，先看本文。

## 1. 当前实现边界

SysDoctor 现在能处理一类真实 Linux 组合故障：服务变慢、偶发 502，同时伴随 CPU 忙循环、CLOSE_WAIT 连接积压、loop 挂载写满和高频错误日志。系统会完成采集、并行分析、跨域根因合并、命令风险审查和 Markdown 报告生成。

已实现的角色：

| 角色 | 职责 |
|---|---|
| Planner | 把用户问题拆成带 capability 的子任务，并触发 DAG 执行 |
| Resource Analyst | 分析进程 CPU/内存等资源证据 |
| Storage Analyst | 分析挂载点、目录占用和磁盘压力 |
| Network Analyst | 分析端口、连接状态和连接积压 |
| Log Analyst | 分析压缩后的错误日志模板 |
| Diagnoser | 汇总 findings，合并跨域证据，形成根因和建议动作 |
| Reviewer | 检查建议命令风险，删除 deny 命令并保留安全提示 |
| Reporter | 根据黑板中的诊断结果生成最终 Markdown 报告 |

尚未实现或不是当前演示路径的内容：自动执行修复、内核 panic 离线取证、跨节点 Hive 调度、多 LoRA 和多模型路由。`hive/` 是额外研究方向，不是 SysDoctor 当前运行所必需。

## 2. 一次运行怎么走

```mermaid
flowchart LR
    U[用户问题] --> P[Planner]
    P --> R[Resource Analyst]
    P --> S[Storage Analyst]
    P --> N[Network Analyst]
    P --> L[Log Analyst]
    R --> D[Diagnoser]
    S --> D
    N --> D
    L --> D
    D --> V[Reviewer]
    V --> D
    D --> T[Reporter]
    T --> O[诊断报告]
```

实际执行不是简单函数调用。Planner 生成 DAG 节点后，四个 Analyst 作为同一波次并发执行；Diagnoser 等四路结果都写完黑板后才启动。Reviewer 的审查结果会回传给 Diagnoser，Reporter 最后读取已经审定的诊断结果。`trace.jsonl` 会记录 assign、task_start、task_end、msg、reply 和 blackboard 事件。

## 3. 每一层的分工

### AIOS / Cerebrum

Cerebrum 负责加载智能体包，AIOS 负责统一排队和调度模型请求。当前默认配置切换为同一本地 `qwen3.5-9b`（阿里 Qwen3.5 小模型系列旗舰；T4 上使用 W4A16/AWQ INT4），**该新模型配置尚未在目标 GPU 上复测**；已验证的历史路径与归档数据基于 `qwen3-8b`，可用 `serve_qwen3_vllm.sh` 回退。它们在系统里是独立的父子 Agent。

我们对 AIOS FIFO 调度做过两处小改：缩短批窗口，以及把批请求交给线程池异步执行。这样同波次请求仍能合批，后续孤立请求不用白等，被拆开的批也不会在 AIOS 内部退化成串行。

### sysprobe-rs

Rust 探针只读采集 Linux 状态，输出带稳定 evidence id 的 JSON。它做四件关键事情：

1. 采集进程、磁盘、网络连接和日志；
2. 把重复日志压缩成模板，避免把几千行日志直接塞给 8B 模型；
3. 给每条可引用数据分配 evidence id；
4. 支持 record/replay，让串行和并行评测看到完全相同的输入。

### sysdoctor_core

公共层包括 `dag.py`、`bus.py`、`llm.py`、`schemas.py` 和 trace 工具。DAG 只关心依赖和并发，Bus 只关心消息、黑板和证据留痕，模型输出格式由 pydantic schema 约束。这样智能体代码不用各自重写调度和通信逻辑。

## 4. 防幻觉不是一句提示词

8B 端侧模型很容易把“像真的”内容写出来，所以系统把可信部分尽量移到确定性代码里：

1. Analyst 只能从 sysprobe 已给出的异常 evidence id 中选择，不能新增 id；
2. `title/detail` 不按模型自然语言复述，而是根据 evidence id 回查探针字段后生成；
3. Diagnoser 引用不存在的 finding 或 evidence 时会被删除；
4. 建议命令由模板生成，并经过 Reviewer 和命令守卫检查，deny 命令不能进入报告；
5. 相同 pid、unit、port 以及明确路径层级关系由硬实体证据图合并，不让模型重新猜测；
6. 没有异常的健康场景允许输出“未发现异常”，不会为了像报告而编根因；
7. 最后用独立审计脚本检查根因引用、关键证据覆盖、action 回指和健康负对照。

硬实体证据图使用 Union-Find：pid/unit/port 完全相等时合并证据，日志路径落在异常挂载内时也合并。没有硬证据的开放语义场景仍会回退到模型诊断，只是这种情况更容易受小模型能力限制。

真实机器上还会有模型服务自身高 CPU 这类单域噪音。系统的处理不是删掉它，而是分层：存在跨域主根因时，单域孤立异常进入“其他观察”；如果全场本来就没有跨域组件，单域故障仍然可以是根因。这样既不会把基础设施噪音夸大为事故原因，也不会掩盖纯磁盘、纯 CPU 这类单域故障。

## 5. 为什么并行能快，但快到不了 4 倍

当前耗时几乎全部集中在四个 Analyst 的并行波次。以实时归档的并行轮次为例，端到端约 1.24s，其中 `t_resource` / `t_disk` / `t_network` / `t_log` 占 1.16–1.21s；Diagnoser 走硬实体证据图快路径约 1ms，Reviewer 约 20ms（多条命令的 guard 已改为线程池并行），Reporter 约 0ms。串行尾部已经不再是主要限制，加速比不再由 Amdahl 尾部决定。

实时探针归档结果是：串行平均 2.38s，并行平均 1.16s，加速比 2.05x，总时间减少 51.3%，6/6 全部通过正确性审计。固定证据回放的对照结果更干净：串行 1.12s，并行 0.53s，加速比 2.09x，总时间减少 52.2%。`runs/sysdoctor-live-direct/serial-vs-parallel.svg` 用同一坐标轴展示了实时模式：节省时间主要来自四个 Analyst 的重叠，而不是后端流程被跳过。

并行接近不了理想 4x 的原因在 Analyst 波次内部：四个模型请求共享同一块 T4 的推理算力，并发请求的吞吐被共享后单路有效延迟变长。回放模式下串行单路约 0.24–0.30s，同一波四路重叠执行整波约 0.49s；实时模式还要叠加各领域 sysprobe 采集耗时，最慢的 resource 探针决定波次尾部。因此优化重点是压缩 Analyst 输入/输出契约和避免串行依赖，而不是再把模型调用拆成更多并行分支。

## 6. 正确性证据

当前保留的验证材料分三层：

| 层次 | 位置 | 说明 |
|---|---|---|
| 单元测试 | `sysdoctor/tests/`、`hive/tests/`、`sysprobe-rs/` | 验证 schema、DAG、Bus、场景、回放、可视化和探针逻辑 |
| 端到端实时/回放 | `runs/sysdoctor-live-direct/`、`runs/sysdoctor-live-bench/`、`runs/offline-demo/` | 验证完整多智能体链路、依赖顺序、双向消息和性能 |
| 多场景矩阵 | `runs/scenario-matrix/` | 组合故障、CPU+日志、磁盘+日志、网络+日志、健康负对照，当前 5/5 正确 |

single-agent 对照在 `runs/sysdoctor-live-single/`。完整上下文超过本地 8192 token 上限；即使只给异常 items，三轮也都漏掉 `log:t1`。这说明多智能体拆分不是为了“显得复杂”，而是为了减少端侧小模型在长上下文里的漏证据问题。

## 7. 主要文件入口

| 文件/目录 | 作用 |
|---|---|
| `sysdoctor/sysdoctor_core/orchestrator.py` | 父子智能体端到端编排 |
| `sysdoctor/sysdoctor_core/dag.py` | DAG 校验、拓扑调度和并发控制 |
| `sysdoctor/sysdoctor_core/bus.py` | 消息、黑板和 trace |
| `sysdoctor/agents/` | 8 类智能体实现 |
| `sysdoctor/tools/sysprobe/` | AIOS 工具封装和 sysprobe 客户端 |
| `sysprobe-rs/` | Rust 只读探针 |
| `sysdoctor/eval/benchmark_parallel.py` | 串/并行正式测量 |
| `sysdoctor/eval/verify_correctness.py` | 诊断正确性审计 |
| `sysdoctor/eval/run_scenario_matrix.py` | 多场景回放矩阵 |
| `sysdoctor/scenarios/` | 故障注入与录制 |
| `runs/` | 已归档证据，不是源代码 |

## 8. 读代码的顺序

建议按这个顺序看：

1. `sysdoctor/sysdoctor_core/orchestrator.py`：先看整体链路；
2. `sysdoctor/sysdoctor_core/dag.py` 和 `bus.py`：看并行、依赖、消息和 trace；
3. `sysdoctor/agents/diagnoser/entry.py`：看防幻觉和跨域合并的核心；
4. `sysdoctor/agents/resource_analyst/entry.py` 等四个 Analyst：看领域分析如何复用同一基类；
5. `sysprobe-rs/src/`：看证据 id、日志模板和回放输入从哪里来；
6. `sysdoctor/eval/`：看结果是怎么被验证的，而不是只看报告文本。
