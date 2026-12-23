# 多智能体联合高性能集群 OS：调研与架构提案

- 代号：**CoAgentOS-Hive（蜂巢）**
- 版本：v0.1（调研稿，未评审）
- 日期：2026-12-07
- 基线：`feature/kiepei`，已合并 `origin/main`（`4683bf6`，合并提交 `b02f2e3`）
- 范围：外部技术调研 + 现有仓库能力评估 + 新系统架构设计 + 落地路线
- 结论状态：**方向已收敛，关键假设待实测**

> 阅读提示：文中把证据分成三级，正文以上标标注。
> **[A]** 官方文档 / 论文 / 项目方发布；**[B]** 工程博客或可复现的第三方实测；**[C]** 二手汇总，只作方向参考，落地前必须自己复测。
> 所有性能数字都绑定具体硬件、模型和配置，**不能直接外推到本项目的比赛机器**。

---

## 0. 摘要

### 0.1 一句话结论

现有 CoAgentOS 已经具备"单机、单模型、多智能体"的骨架，但它离"集群 OS"差的不只是加几台机器，而是**三个内核层面的缺失**：

1. **调度器是玩具级**：固定 1 秒批处理窗口、无优先级、无超时、无背压、无准入控制；
2. **没有模型面**：请求不携带模型偏好，路由只取"第一个可用模型"，多模型/多副本/LoRA 全部不可用；
3. **没有节点面**：队列、上下文、记忆、用户态全部是进程内状态，无法跨进程，更无法跨节点。

因此新系统不应该在 AIOS 上继续打补丁，而应该把"**协作内核 + 资源内核 + 集群内核**"三层重新划清边界：AIOS 的 `/query` 协议和 SDK 生态保留，调度与模型路由整体替换，集群层按"先单机多进程、再多机"的顺序增量建设。

### 0.2 目标形态

```
用户/上层应用
   │  一次任务（自然语言或结构化请求）
   ▼
┌─────────────────────────── 协作内核 Agent Kernel ───────────────────────────┐
│ 任务 DAG · Agent Actor（有界邮箱）· 上下文分段 · 记忆 · 验证器 · 预算/配额   │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │  一次 LLM / 工具调用（带 SLO、预算、前缀哈希）
┌───────────────────────────────▼─────────────────────────────────────────────┐
│                      资源内核 Model Kernel                                   │
│ SLO 调度 · 动态批处理 · 背压/准入 · 模型路由 · 级联升级 · KV 感知 · 取消传播 │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                │  一次推理请求（带模型、adapter、KV 位置）
┌───────────────────────────────▼─────────────────────────────────────────────┐
│                      集群内核 Cluster Kernel                                 │
│ 节点注册/心跳 · 副本放置 · 扩缩容 · KV 索引 · 故障转移 · 跨节点传输          │
└───────────────────────────────┬─────────────────────────────────────────────┘
                                ▼
                vLLM / SGLang / llama.cpp（8B 及以下模型副本池）
```

### 0.3 三条设计原则

1. **确定性的工作下沉，不确定的判断交给模型**：阈值、路由、校验、批处理全部由代码完成，模型只做窄判断。这是小模型可靠性的第一性原理，也是现有 sysdoctor 已经验证过的做法。
2. **批处理友好优先于单请求最快**：8B 模型单请求延迟已经够用，系统的瓶颈在吞吐和成本。调度必须以"让 vLLM 持续有 batch 可跑"为目标，而不是让每个请求尽早出发。
3. **先单机跑满，再谈多机**：单卡 8B 的并发上限、KV 命中率、真实吞吐没有测出来之前，任何集群设计都是猜测。M0 必须先做基线测量。

### 0.4 预期收益（待实测，不是承诺）

| 指标 | 现状（估计） | 目标 | 依据 |
|---|---|---|---|
| 峰值并发子任务 | 4（`SD_MAX_PARALLEL`） | 16–32（单卡 8B） | vLLM 连续批处理 + 动态批处理 |
| 端到端 P95 延迟 | 上游默认 1s 批窗口（当前补丁已降至 20ms） | 降低 30%–50% | 缩短固定窗口 + 异步批执行 + 前缀缓存 |
| 每任务 token 成本 | 无统计 | 降低 40%–60% | 上下文压缩 + 级联 + 输出约束 |
| 任务成功率 | 未测 | ≥ 单大模型基线 | 验证器 + 证据护栏 + 专精 LoRA |
| 多机扩展 | 不支持 | 线性扩展推理副本 | KV 感知路由 + 无状态控制面 |

---

## 1. 调研方法与边界

### 1.1 方法

1. **先读自己**：用代码探索覆盖 `AIOS/`（内核 2.7 万行）、`Cerebrum/`（SDK）、`sysdoctor/`（应用层）、`sysprobe-rs/`（Rust 探针），确认事实而非文档描述；
2. **再读外部**：按"模型面 → 内核面 → 集群面 → 协作面 → 安全面"五层做检索，优先官方文档、论文、项目 release note；
3. **最后对齐**：把外部结论映射到本仓库的具体文件与接口，给出"保留 / 替换 / 新增"清单，而不是写一份通用综述。

### 1.2 边界

- **不做**：通用 K8s 平台、训练框架、模型预训练、商业 API 比价；
- **重点**：8B 及以下模型的服务效率、多智能体编排的可靠性、单机到多机的演进路径；
- **时间**：外部资料检索截止 2026-12-07。这个领域版本变化很快，落地前需按锁定版本复核。

### 1.3 调研的局限

- 大量 2026 年的数据来自二手博客，原始出处需要逐条回溯；
- 不同厂商的 benchmark 口径不一致（并发数、输入输出长度、量化方式），横向对比只能看趋势；
- 本仓库没有可用的 GPU 环境，所有性能结论都是"设计假设"，M0 必须实测。

---

## 2. 现状评估：我们到底有什么

### 2.1 三层现状

| 层 | 组件 | 成熟度 | 关键事实 |
|---|---|---|---|
| 内核 | `AIOS/aios` + `runtime/launch.py` | 可运行，单机 | FastAPI `/query`，FIFO/RR 两种调度器，多后端适配器，工具/记忆/存储管理器 |
| SDK | `Cerebrum/cerebrum` | 可用，但有硬伤 | 裸 `requests.post` 无超时；`run-agent` 可用；本地 agent 包 `entry.py + config.json` |
| 应用 | `sysdoctor` | 骨架完成约 30% | 只有 `storage_analyst` 一个角色；总线/DAG/schema/证据护栏/trace 已完成；`eval/`、`scenarios/` 为空 |
| 探针 | `sysprobe-rs` | 主线 6 个子命令已实现 | `brief/resource/disk/net/log/guard` + `record` 回放；输出契约 `docs/INTERFACE.md` 已冻结 |

### 2.2 内核的四个硬伤（代码级）

**（1）FIFO 调度器不适合 agent 负载**

*注：下述描述针对调研时的**上游 AIOS 基线**；本仓库当前 `AIOS/aios/scheduler/fifo_scheduler.py` 已将默认 `batch_interval` 改为 `0.02` 秒（可通过 `AIOS_LLM_BATCH_INTERVAL` 覆盖）并将批执行移入线程池。*

`AIOS/aios/scheduler/fifo_scheduler.py` 上游默认 `batch_interval` 为 1.0 秒：每 1 秒醒来一次，把队列里**所有**请求一次性取走（无上限），交给 LLM 适配器整批执行，整批返回后才取下一批。后果：

- 轻载时每个请求至少多等 1 秒；
- 重载时队头阻塞，一个慢请求拖住整批；
- 没有优先级，交互式请求和后台批处理排同一个队；
- 没有超时/取消，`syscall.join()` 无 timeout（`aios/syscall/syscall.py:185`）。

**（2）线程数随请求数爆炸**

`aios/llm_core/adapter.py:553` 按模型分组开线程池，`:644` 再按组内请求数开第二个线程池，线程数约等于本批请求数，没有全局并发上限，也没有显存/KV 预算约束。

**（3）路由等于没有路由**

`aios/llm_core/routing.py` 的 `SequentialRouting` 实际是"取第一个可用模型"；`SmartRouting` 依赖 ChromaDB 历史相似查询和 LiteLLM 价格表，对本地模型没有意义。请求本身不携带"我要哪个模型/哪个 adapter"的字段（`LLMQuery` 有 `llms` 列表，但 sysdoctor 的包装层没有传）。

**（4）一切都是进程内状态**

四个全局 `queue.Queue`（`aios/hooks/stores/_global.py`）、`context_dict`、`_known_user_ids`、`proc/*.json`、ChromaDB 本地目录、Redis `localhost`——单进程单 worker 假设贯穿全栈。任何"多节点"设计都必须先把这些状态外置或分区。

### 2.3 SDK 的硬伤

- `cerebrum/utils/communication.py:39-56`：`requests.post` 无 timeout、无重试、无连接池配置；
- `cerebrum/client.py` 不存在，但 `utils/run_agent.py:2` 在 import 它——这条路径实际不可运行；
- `cerebrum/manager/agent.py` 加载 agent 时按文件路径 import，**entry.py 不能写相对导入**（sysdoctor 已遵守）；
- 工具注册表是静态字典 `cerebrum/tool/core/registry.py`，无动态发现、无健康检查、无版本。

### 2.4 应用层现状

`sysdoctor` 已经把"小模型 + 结构化输出 + 证据校验 + DAG 调度"的关键机制跑通了一半：

- `sysdoctor_core/dag.py`：Kahn 环检测、`hard` 依赖、`status="wait"` 动态加依赖；
- `sysdoctor_core/base.py`：先写黑板再回信、异常兜底、证据 ID 剔除；
- `sysdoctor_core/llm.py`：温度/超时/JSON 校验重试，`BoundedSemaphore(SD_MAX_PARALLEL=4)`；
- `sysdoctor_core/trace2mermaid.py`：trace → 时序图/甘特图。

但它只有 1 个 agent 实现，没有接内核的模型路由，也没有集群概念。**它更适合作为新系统的第一个 workload 和回归测试集，而不是继续独立演进。**

### 2.5 结论

现有代码的价值不在"已经实现了多少功能"，而在**接口契约已经稳定**：

- `sysprobe` 的 JSON 契约（`docs/INTERFACE.md`）可以直接复用；
- agent 包格式（`entry.py + config.json`）可以直接复用；
- trace 事件格式（`sysdoctor_core/bus.py`）可以升级为集群级 trace 的基础。

新系统应当**保留契约、替换实现**，而不是推倒重来。

---

## 3. 外部技术地图（2026）

### 3.1 小模型（≤8B）的能力边界

**结论：在"窄任务 + 结构化输出"的前提下，3B–8B 已经够用；在开放式长程推理上，仍然明显弱于大模型。**

证据与信号：

- 2026 年 3 月一份本地模型工具调用实测（13 个模型、8 项测试）中，Qwen3.5-4B 通过率 97.5%，Qwen3-8B 为 85%，Phi-4-mini 在 JSON 遵循和"工具失败后自我修正"上表现突出 **[C]**（个人测试，样本小，仅作方向参考）。
- 多篇 2026 年的工程总结给出同一个经验：1B–15B 的模型适合做**分类、抽取、格式化重写、工具选择**这类"输出短、格式固定、答案由输入决定"的任务，成本比前沿模型低 10–50 倍 **[C]**。
- 反例同样明确：在开放式研究、多跳推理、长程规划上，小模型仍然需要外部结构（分解、验证、重试）才能接近大模型 **[B]**。

**对本项目的含义**：不要试图让 8B 模型"更聪明"，而要把任务切到它擅长的形状。这与 sysdoctor 的既有设计（每角色一个窄职责、Planner 只做选择题、Reporter 只写摘要）一致。

### 3.2 推理引擎：能力已经够，缺的是编排

| 能力 | vLLM | SGLang | llama.cpp | 对小模型的价值 |
|---|---|---|---|---|
| 连续批处理 / PagedAttention | ✅ | ✅ | 部分 | 吞吐基础 |
| 前缀缓存 | block hash **[A]** | RadixAttention **[A]** | prompt cache | 共享 system prompt 时 TTFT 大降 |
| 结构化输出 / JSON Schema | ✅ | ✅ | GBNF | 小模型可靠性的关键 |
| 投机解码 | EAGLE-3 等 **[A]** | ✅ | draft model | 解码加速 1.2–2x |
| 多 LoRA | ✅ 按请求切换 **[A]** | ✅ | ADAPTER | 一个基座服务多个角色 |
| 量化 | FP8/AWQ/GPTQ | 同左 | GGUF Q4 | 显存减半，吞吐提升 |
| P/D 分离 | v0.31+ 支持 **[B]** | ✅ | ❌ | 多机长上下文场景 |

关键事实：

- vLLM 与 SGLang 在 2026 年的差距"对多数生产负载已经很小"，选型主要看**负载形状**：共享长前缀多（agent 系统）偏 SGLang，通用/生态/多硬件偏 vLLM **[B]**。
- EAGLE-3 在 PayPal 的 8B 商务 agent 上（2×H100，vLLM）报告 **22%–49% 吞吐提升、18%–33% 延迟降低**，gamma=3 的接受率约 35.5%，输出质量由 LLM-as-Judge 确认无退化 **[B]**（arXiv 2604.19767）。
- 多 LoRA 的收益来自"共享基座 + 小适配器"：一个 FP16 7B 基座约 14GB，典型 LoRA 只有 10–80MB；S-LoRA/Punica 的核心是把不同 adapter 的请求合批 **[A]**。
- 前缀缓存对 agent 系统尤其重要：system prompt、工具说明、few-shot 样例在每次调用中重复，命中后可以跳过这部分 prefill。

**对本项目的含义**：推理引擎不要自己写。新系统的价值在**调度器如何把请求组织成对引擎友好的 batch**，以及**路由如何提高 KV 命中率**。

### 3.3 多智能体：什么时候值得拆

这是 2026 年最重要的一组反直觉证据：

- Anthropic 的生产级研究系统（orchestrator + 并行 subagent）在内部研究评测上比单 agent 高 **90.2%**，但 token 消耗约为普通对话的 **15 倍**（单 agent 约 4 倍）**[A]**（Anthropic Engineering, 2025-06）。
- 同一份复盘指出：在 BrowseComp 上，**token 用量一项就解释了 80% 的性能方差**；多智能体的收益主要来自"并行探索 + 独立上下文窗口"，而不是"多个模型互相讨论"**[A]**。
- 2026 年的多篇综述与实测给出适用边界：**广度优先、可并行、信息量超过单窗口**的任务适合多智能体；**强顺序依赖、共享状态**的任务拆分后通常更差 **[B]/[C]**。
- 常见失败模式：角色拆得过细、子 agent 重复劳动、汇总阶段信息丢失、协调开销超过收益 **[B]**。

**对本项目的含义**：

1. 多智能体不是目的，**并行 + 上下文隔离**才是收益来源；
2. 必须做基线对比（单 agent vs 多 agent），并如实报告；
3. 角色数量控制在"能并行的子任务数"量级，不要为了角色数而拆角色；
4. 汇总节点（Diagnoser）要做"结构化压缩"，不能把子 agent 的全文直接拼接。

### 3.4 模型路由与级联

- 级联（cascade）的经典结论：先用便宜模型，打分器判断不可靠再升级，可在匹配最强模型表现的同时大幅降本（FrugalGPT 报告最高 98% 成本降低，属于上界）**[A]**。
- 学习型路由（RouteLLM）用人类偏好数据训练二分类器，报告在多个基准上成本降低 2 倍以上且质量不降 **[A]**；预测型路由的固定开销约 2–35ms **[B]**。
- 生产经验：不要按单价路由，要按"每个被采纳回答的成本"路由；级联链要有上限，否则供应商故障时成本会成倍放大 **[B]**。

**对本项目的含义**：本地只有 8B 模型时，"级联"不是升级到 GPT-4，而是**升级到更大的本地模型 / 更多采样 / 更强的验证器 / 人工确认**。路由的第一目标不是省钱，而是**把请求放到正确的模型副本和 adapter 上**。

### 3.5 集群层：不要重复造 K8s

2026 年的集群推理栈已经分层得很清楚 **[A]/[B]**：

| 层 | 代表 | 职责 |
|---|---|---|
| 推理引擎 | vLLM / SGLang / TensorRT-LLM | 单副本内的批处理、KV 管理、并行 |
| 推理控制面 | **llm-d**、**NVIDIA Dynamo** | 多副本编排、P/D 分离、KV 感知路由、KV 传输 |
| K8s 编排 | Grove、LeaderWorkerSet、KServe | 多组件工作负载的声明式启动与扩缩 |
| 调度器 | Volcano、Kueue、KAI Scheduler | Gang、队列、配额、拓扑感知 |
| GPU 共享 | MIG、MPS、time-slicing、DRA | 切分/共享/隔离 |
| 数据面 | NIXL、Mooncake、LMCache | KV cache 的跨节点传输与分层存储 |

关键事实：

- **P/D 分离**的动机是 prefill 是算力密集、decode 是显存带宽密集，混部会互相干扰；分离后可以独立扩缩 **[A]**。
- **KV 感知路由**的收益取决于"避免重算 prefill 的时间"是否大于"排队 + 传输"的成本；不是所有请求都值得跨节点复用 **[B]**。
- GPU 共享方案没有银弹：MIG 硬件隔离但需要特定卡；MPS 吞吐高但故障不隔离；time-slicing 最灵活但上下文切换有开销 **[B]**。
- 对 8B 模型来说，单卡（24GB）通常就能放下一个 BF16 副本；**多机的主要动机是副本数和高可用，而不是模型放不下**。这与 70B+ 的场景完全不同。

**对本项目的含义**：

1. 第一阶段**不要引入 K8s**。单机多进程 + 自研控制面足够，复杂度低一个数量级；
2. 但要**预留接口**：节点注册、副本描述、KV 位置，将来可以映射到 llm-d/Dynamo 的概念；
3. 8B 集群的核心问题是"副本数 × 并发 × KV 命中"，不是张量并行。

### 3.6 协议：MCP 管工具，A2A 管协作

- MCP 在 2026-07-28 的规范中改为**无状态请求/响应**（每个请求自包含，移除 initialize 握手和 session 头），更适合 Serverless/Edge 部署 **[A]**；
- A2A 负责 agent 之间的任务委派、能力发现、结果回传；IBM 的 ACP 已于 2025-08 并入 A2A **[B]**；
- 工程共识：**MCP 是"手"（工具），A2A 是"脑"（委派）**，两者互补 **[B]**。

**对本项目的含义**：内部总线不必照搬 A2A 的完整协议，但**消息语义要对齐**（task / update / artifact / cancel），这样将来接入外部 agent 时不用重写。工具侧继续用 MCP 兼容格式，sysprobe 可以包装成 MCP server。

### 3.7 安全与隔离

- Agent 执行的是**动态生成、未经审查的代码**，威胁模型与传统应用不同；普通容器共享宿主内核，不足以隔离 **[B]**；
- 隔离梯度：容器（~500ms 启动）→ gVisor（~100ms）→ microVM（Firecracker ~125ms）→ 完整 VM；隔离越强，开销越大 **[B]**；
- 生产趋势：默认隔离（opt-out）、文件 + 网络双隔离、沙箱与审批解耦 **[B]**。

**对本项目的含义**：sysdoctor 默认只读，第一阶段只需要"命令守卫 + 参数白名单 + 无 shell"；真正执行修复命令时再引入沙箱（gVisor 或 microVM），并把"人工确认"作为策略层的一部分。

### 3.8 记忆与上下文

- MemGPT/Letta 的分层（core / recall / archival）已经成为事实标准；MemOS 进一步把记忆做成可调度的资源 **[B]**；
- 关键工程教训：记忆操作不能卡在用户等待路径上；写入要 dedup/merge，否则 archival 会退化成垃圾场；小模型自主管理记忆容易"调度混乱" **[B]**；
- 2026 年的共识是"短周期靠上下文工程，长周期靠记忆层"，生产系统往往两者兼用 **[B]**。

**对本项目的含义**：记忆由**内核按规则管理**，不要让 8B 模型自己决定何时读写；热路径只做"上下文分段 + 前缀缓存"，冷路径才做摘要和归档。

---

## 4. 关键结论（十条）

1. **小模型的瓶颈不在参数，而在任务形状**：窄任务 + 结构化输出 + 代码护栏，可以让 4B–8B 在特定任务上接近大模型；开放式推理仍然不行。
2. **多智能体的收益来自并行和上下文隔离，不来自"讨论"**：Anthropic 的数据是 +90.2% 质量、15× token；拆之前先证明任务可并行。
3. **推理引擎已经提供了几乎所有单机优化**：前缀缓存、连续批处理、投机解码、多 LoRA、结构化输出。OS 层要做的是**把请求组织好**，不是重写引擎。
4. **固定 1 秒批处理是小模型集群的头号敌人**：它同时增加延迟和降低吞吐，必须换成动态窗口 + 背压。
5. **KV 命中率是 agent 系统的第一性能指标**：共享 system prompt、工具说明、历史摘要都能命中前缀缓存；路由要感知 KV 位置。
6. **8B 集群不需要张量并行**：单卡一个副本，多机是为了副本数和高可用；P/D 分离在 8B 上收益有限，除非长上下文占比很高。
7. **级联的本地版本是"升级到更强模型/更多采样/人工"**：不要为了省钱牺牲正确率；按"每个被采纳回答的成本"评估。
8. **多 LoRA 是"一基座多角色"的最优解**：比部署多个独立模型省显存，比纯 prompt 专精效果更好；适合 Planner/Reviewer 等固定角色。
9. **协议要对齐 MCP/A2A 的语义，但不必照搬实现**：内部总线先做轻量版，保留 task/artifact/cancel 语义即可。
10. **先测基线，再谈架构**：单卡 8B 的真实并发、KV 命中、TTFT/TPOT 没有测出来之前，所有集群设计都是猜测。

---

## 5. 新系统设计：CoAgentOS-Hive

### 5.1 设计目标与非目标

**目标**

- G1：单节点内，让 8B 及以下模型的**吞吐**和**KV 命中率**最大化；
- G2：让多智能体任务的**成功率**在 8B 上达到可用水平（≥ 单大模型基线）；
- G3：从单机到多机**线性扩展**推理副本，控制面不成为瓶颈；
- G4：所有决策**可观测、可回放、可审计**（trace 是一等公民）；
- G5：保留现有 SDK/agent 包/sysprobe 契约，迁移成本可控。

**非目标**

- 不做通用容器平台（不替代 K8s）；
- 不做模型训练/微调平台（LoRA 训练属于离线流程）；
- 不做跨厂商 API 聚合网关（先服务本地模型）；
- 不追求"任意任务全自动"，允许人工确认节点。

### 5.2 总体架构：三层内核 + 五个平面

```
┌────────────────────────────── 控制面（Control Plane）──────────────────────────────┐
│  API Gateway（OpenAI 兼容 + 原生任务 API）   Console（只读看板）   Policy/Budget     │
└───────────────┬──────────────────────────────────────────────────────┬─────────────┘
                │                                                      │
┌───────────────▼──────────────┐   ┌──────────────────────────────────▼─────────────┐
│ 协作内核 Agent Kernel        │   │ 资源内核 Model Kernel                          │
│ · Agent Registry / Actor     │   │ · Request Queue（多级）                        │
│ · Task DAG / Scheduler       │   │ · Batch Builder（动态窗口）                    │
│ · Mailbox（有界）/ Bus       │   │ · Admission Control（token/KV/并发）           │
│ · Context Segments           │   │ · Model Router（能力/KV/负载/成本）            │
│ · Memory（hot/cold）         │   │ · Cascade Controller                           │
│ · Validator Pipeline         │   │ · Cancellation / Retry / Timeout               │
└───────────────┬──────────────┘   └──────────────────┬─────────────────────────────┘
                │                                     │
┌───────────────▼─────────────────────────────────────▼─────────────────────────────┐
│ 集群内核 Cluster Kernel                                                            │
│ Node Registry · Replica Manager · Placement · KV Index · Health · Failover        │
└───────────────┬────────────────────────────────────────────────────────────────────┘
                ▼
┌────────────────────────────── 数据面（Data Plane）─────────────────────────────────┐
│ vLLM / SGLang 副本池（每副本：模型 + adapter + KV blocks）   sysprobe / 工具沙箱    │
└────────────────────────────────────────────────────────────────────────────────────┘
```

五个平面与三层内核的对应关系：

| 平面 | 归属 | 职责 |
|---|---|---|
| Model Plane | 数据面 | 模型副本、adapter、量化、引擎参数 |
| Kernel Plane | 资源内核 | 调度、批处理、路由、级联、取消 |
| Cluster Plane | 集群内核 | 节点、副本、放置、KV、故障 |
| Agent Plane | 协作内核 | 任务、DAG、Actor、上下文、记忆、验证 |
| Control & Safety Plane | 控制面 | 网关、策略、预算、审计、沙箱、看板 |

### 5.3 Model Plane：模型副本与能力描述

**Model Replica 描述符**（注册到集群内核）：

```json
{
  "replica_id": "qwen3-8b@node-a:gpu0",
  "model": "Qwen3-8B",
  "backend": "vllm",
  "endpoint": "http://10.0.1.11:8091/v1",
  "node": "node-a",
  "gpu": {"type": "RTX 4090", "vram_gb": 24, "count": 1},
  "quantization": "fp8",
  "max_context": 8192,
  "max_concurrency": 8,
  "adapters": ["planner-lora", "reviewer-lora"],
  "capabilities": ["json", "tool_call", "zh", "code"],
  "cost_per_1k_tokens": 0.0,
  "health": "ready",
  "kv": {"block_size": 256, "total_blocks": 12000, "free_blocks": 8000}
}
```

**能力描述的用途**：路由第一层按能力过滤（需要 JSON 的请求不发给不支持结构化输出的副本），第二层按 KV 命中和负载排序，第三层按成本/延迟。

**引擎参数基线**（8B、单卡 24GB）：

```bash
vllm serve Qwen/Qwen3-8B \
  --served-model-name qwen3-8b \
  --max-model-len 8192 \
  --gpu-memory-utilization 0.90 \
  --enable-prefix-caching \
  --max-num-seqs 16 \
  --max-num-batched-tokens 8192 \
  --enable-lora --max-loras 4 --max-lora-rank 32
```

> 参数需按实际显存和模型版本复核；`--max-num-seqs` 与 KV block 数是联动的，不是越大越好。

### 5.4 Kernel Plane：调度器设计

#### 5.4.1 请求模型

每个 LLM 请求携带以下元数据（由协作内核注入）：

```python
@dataclass
class ModelRequest:
    request_id: str
    agent_id: str
    task_id: str
    messages: list[dict]
    model_policy: ModelPolicy       # 允许的模型集合 + 偏好
    priority: int                   # 0=交互, 1=普通, 2=后台
    deadline_ms: int | None         # EDF 用
    token_budget: int               # 输出上限
    prefix_hash: str                # 由系统提示词 + 工具说明算出
    idempotency_key: str            # 重试/迁移用
    attempt: int = 0
```

#### 5.4.2 多级队列 + 动态批处理

```
             ┌──────────────┐
交互请求 ───▶│ P0 队列       │──┐
             ├──────────────┤  │    ┌─────────────────┐    ┌──────────────┐
普通请求 ───▶│ P1 队列       │──┼──▶│ Batch Builder   │──▶│ Model Router │
             ├──────────────┤  │    │ 动态窗口 + 配额  │    └──────┬───────┘
后台请求 ───▶│ P2 队列       │──┘    └─────────────────┘           │
             └──────────────┘                                      ▼
                                                          副本执行队列
```

批处理规则（替代固定 1 秒）：

- **最小等待** `min_wait_ms=5`：给同波次请求一个短暂的聚合窗口；
- **最大等待** `max_wait_ms=50`：P0 请求不允许等太久；
- **批次上限**：`max_batch_tokens`（例如 8192）和 `max_batch_size`（例如 16），任一达到就立即发车；
- **优先级配额**：每轮至少给 P0 留一个槽位，避免被 P2 饿死；
- **背压**：当副本队列深度 > 阈值或 KV 空闲块 < 阈值时，拒绝新请求并返回 `retry_after`，而不是无限排队。

伪代码：

```python
def build_batch(self, now):
    batch, tokens = [], 0
    for q in (self.p0, self.p1, self.p2):
        while q and len(batch) < self.max_batch_size:
            req = q.peek()
            if tokens + req.est_tokens > self.max_batch_tokens:
                break
            if req.priority > 0 and now - self.last_dispatch < self.min_wait_ms / 1000:
                break
            batch.append(q.pop())
            tokens += req.est_tokens
        if batch and now - batch[0].enqueue_at >= self.max_wait_ms / 1000:
            break
    return batch
```

#### 5.4.3 路由：能力 → KV → 负载 → 成本

打分函数（越小越好）：

```
score(replica) =
    w_cap   * (0 if 能力匹配 else ∞)
  + w_kv    * (1 - kv_hit_ratio(replica, prefix_hash))
  + w_queue * queue_depth(replica) / max_concurrency
  + w_cost  * cost_per_1k(replica)
  + w_aff   * (0 if replica.adapter 命中 else penalty)
```

目标设计为：排序后取 top-k，用 **power-of-two-choices** 在 top-2 中随机选一个，避免所有请求同时打到同一个副本。*注：当前已实现的 `hive/hive/kernel/router.py:choose_replica()` 为确定性 **argmax**（按最高分选取、同分按副本名排序，以保证单测与排障可复现），尚未启用随机 P2C。*

#### 5.4.4 级联（Cascade）

不是"小模型失败就找大模型"，而是三级策略：

| 级别 | 触发 | 动作 | 成本 |
|---|---|---|---|
| L1 重试 | JSON 不合法 / 超时 | 同副本，温度降低，带错误信息重试 | +1 次调用 |
| L2 自一致性 | 关键判断（根因/审查） | 采样 3 次，多数投票 | +2 次调用 |
| L3 升级 | 置信度低 / 验证器不通过 | 换更强模型（同集群内更大副本或云端） | 高 |
| L4 人工 | L3 仍不通过 | 转人工确认队列 | 最高 |

每次升级都写 trace（`cascade` 事件），用于统计升级率和成本。

#### 5.4.5 取消与超时传播

- 每个请求带 `deadline_ms`；调度器在出队和路由时各检查一次；
- 上游任务失败或用户取消时，向该 `task_id` 的所有在途请求发送 cancel，释放 KV 和线程；
- 副本侧通过 OpenAI 兼容接口的 abort（vLLM 支持请求取消）或直接丢弃响应；
- 幂等键保证重试不会产生重复副作用。

### 5.5 Cluster Plane：从单机到多机

#### 5.5.1 阶段一：单机多进程（必做）

```
hive-controller (1 进程)
├── agent-worker × N（协作内核 + agent 运行时）
├── model-proxy × M（每副本一个轻量代理，负责健康检查/计数）
└── vllm replica × M（独立进程，GPU 绑定）
```

- 控制面与数据面用本地 UDS 或 HTTP；
- agent worker 无状态，可水平扩展；
- trace 写本地 JSONL + 可选 OTLP；
- 这一阶段就能验证调度、路由、KV 感知的全部逻辑。

#### 5.5.2 阶段二：多机（按需）

- 节点 agent（`hive-node`）注册：节点 ID、GPU、显存、副本列表、KV 容量；
- 控制面维护全局视图，**不做全局锁**：每个副本的队列由本地代理管理，控制面只做放置和路由决策；
- agent worker 可以跑在任意节点，通过控制面获取路由表；
- 故障检测：心跳 3s，连续 3 次失败标记 `unhealthy`，触发副本摘除和请求重放；
- KV 跨节点复用作为可选优化（先只做同节点/同副本）。

#### 5.5.3 放置策略

- **binpack**：尽量把副本填满一台机器，减少跨机流量；
- **拓扑感知**：同一 TP 组/NVLink 域优先同机；
- **反亲和**：同一模型的副本分散到不同节点，保证高可用；
- **扩缩容**：按 `queue_depth`、`kv_utilization`、`p99_ttft` 三个信号，冷却时间 ≥ 60s。

#### 5.5.4 KV 索引

- 本地：直接使用引擎的前缀缓存（vLLM APC / SGLang RadixAttention），控制面只记录"哪个副本有哪些前缀"的**摘要索引**；
- 跨节点：可接 LMCache/NIXL；但先证明收益（命中率、传输成本），再启用；
- 索引键：`hash(prefix_tokens[:block_size])`，block_size 与引擎对齐（默认 256）。

### 5.6 Agent Plane：协作内核

#### 5.6.1 Agent Actor 模型

每个 agent 是一个有界邮箱的 Actor：

```python
class AgentActor:
    name: str
    capabilities: list[str]
    inbox: asyncio.Queue  # maxsize=64，满则背压
    state: str            # idle/ready/running/waiting/done/failed
    budget: Budget        # token/时间/调用次数
    context: ContextSegments
```

- 邮箱有界：生产快于消费时阻塞上游，而不是无限堆积；
- 状态机显式：`waiting` 时记录等待对象（reply/tool/model），超时转 `failed`；
- 预算：每个 agent 有 token 上限，超预算时降级（更短的上下文/更小的模型）。

#### 5.6.2 任务 DAG

复用 `sysdoctor_core/dag.py` 的校验与调度，但做三点增强：

1. **波次感知**：同一波次的节点一起入队，方便批处理；
2. **预算传播**：上游把剩余预算传给下游，避免"上游花光、下游没 token"；
3. **失败语义**：`hard`（下游跳过）/`soft`（下游继续）/`compensate`（执行补偿节点）三档。

#### 5.6.3 上下文分段

```
┌─ Segment 0: System（角色说明 + 规则 + 输出 schema）  ← 稳定，命中前缀缓存
├─ Segment 1: Task（任务描述 + 关注点）                  ← 半稳定
├─ Segment 2: Evidence（工具输出/上游结果）              ← 变化，按预算截断
├─ Segment 3: Scratch（中间推理/草稿）                   ← 可选，默认不进下一轮
└─ Segment 4: Memory（召回的记忆片段）                   ← 冷路径注入
```

规则：

- Segment 0/1 尽量稳定，提高前缀命中；
- Segment 2 由 Rust/Python 预处理压缩（sysprobe 已经在做）；
- 超过预算时先丢 Segment 3，再截断 Segment 2，最后压缩 Segment 1；
- 每次调用记录 `prompt_tokens / cached_tokens / completion_tokens`。

#### 5.6.4 验证器流水线

```
模型输出
  → Schema 校验（pydantic）
  → 引用校验（证据 ID 是否存在）
  → 规则校验（命令 guard / 数值范围 / 枚举）
  → 语义校验（可选：第二个模型或同一模型换提示词）
  → 通过 / 重试 / 升级 / 人工
```

这是小模型可靠性的核心。sysdoctor 已经实现了前两步，新系统把它产品化为**可配置的验证器链**。

#### 5.6.5 记忆

| 层 | 存储 | 写入 | 读取 |
|---|---|---|---|
| Working | 上下文窗口 | 每轮自动 | 每轮 |
| Recall | 摘要 + 最近 N 轮 | 任务阶段结束时 | 任务开始时 |
| Archival | 向量 + BM25 混合 | 冷路径异步 | 按需检索 |

原则：

- **热路径不写记忆**：写入走异步队列，避免增加用户等待；
- **去重合并**：同一事实多次出现时合并，避免 memory rot；
- **小模型不自主管理**：由内核按规则决定换入换出。

### 5.7 Control & Safety Plane

- **API Gateway**：OpenAI 兼容 `/v1/chat/completions` + 原生 `/v1/tasks`（提交 DAG）；
- **策略**：模型白名单、每租户/每 agent 的 token 预算、数据脱敏开关；
- **沙箱**：工具执行默认在受限环境（无网络、只读文件系统、seccomp）；需要写操作时走 gVisor/microVM；
- **审计**：每次模型调用、工具调用、路由决策、升级都写 trace；trace 可回放为一次完整任务；
- **看板**：队列深度、KV 命中率、P99 TTFT、token 成本、升级率、失败原因分布。

### 5.8 一次任务的完整数据流

```mermaid
sequenceDiagram
    participant U as 用户
    participant G as Gateway
    participant A as Agent Kernel
    participant P as Planner
    participant W as Workers(×4)
    participant R as Model Router
    participant V as vLLM Replica
    participant D as Diagnoser/Reviewer

    U->>G: 提交任务
    G->>A: 创建 Task DAG
    A->>P: 派发 plan（预算：2k token）
    P->>R: LLM 请求（prefix_hash, deadline）
    R->>V: 路由到 KV 命中最高的副本
    V-->>P: 计划 JSON
    par 波次 2
        A->>W: 并行派发 4 个分析子任务
        W->>R: 4 个请求（同波次，可合批）
        R->>V: 批量下发
        V-->>W: 4 份 findings
    end
    A->>D: 汇总（结构化压缩）
    D->>R: 诊断请求（关键节点，自一致性 ×3）
    R->>V: 3 次采样
    V-->>D: 投票结果
    D->>D: 验证器流水线
    D-->>A: 诊断 + 修复方案
    A->>U: 报告 + trace
```

### 5.9 针对 ≤8B 的十二个性能杠杆

按"收益/成本"排序，前六项必做，后六项按需：

| # | 杠杆 | 作用 | 实现位置 | 预期收益 | 成本 |
|---|---|---|---|---|---|
| 1 | 任务窄化 | 质量 | Agent 设计 | 高 | 低 |
| 2 | 结构化输出/约束解码 | 可靠性 | 引擎参数 + schema | 高 | 低 |
| 3 | 验证器 + 证据护栏 | 幻觉 | 协作内核 | 高 | 低 |
| 4 | 前缀缓存（稳定 Segment 0/1） | TTFT/吞吐 | 上下文分段 + 路由 | 高 | 低 |
| 5 | 动态批处理 | 吞吐 | 资源内核 | 高 | 中 |
| 6 | 上下文压缩（Rust 预处理） | token | sysprobe/工具层 | 中高 | 中 |
| 7 | 投机解码（EAGLE-3） | 解码速度 | 引擎参数 | 中（1.2–2x） | 中 |
| 8 | 量化（FP8/AWQ） | 显存/吞吐 | 模型部署 | 中高 | 中 |
| 9 | 多 LoRA | 角色专精 | 引擎 + 路由 | 中 | 中 |
| 10 | 级联/自一致性 | 质量 | 资源内核 | 中 | 高（token） |
| 11 | KV 感知路由 | TTFT | 资源内核 | 中 | 中 |
| 12 | 跨节点 KV 复用 | 长上下文 | 集群内核 | 低–中 | 高 |

> 关键取舍：**第 9 项之前不要做第 12 项**。跨节点 KV 传输的复杂度远高于收益，除非长上下文请求占比超过 30%。

---

## 6. 与现有代码的差异和改造清单

### 6.1 保留

| 资产 | 原因 |
|---|---|
| `sysprobe` JSON 契约（`docs/INTERFACE.md`） | 已冻结，Rust 侧实现完整，是"确定性下沉"的样板 |
| agent 包格式（`entry.py + config.json`） | Cerebrum 生态兼容，迁移成本最低 |
| `sysdoctor_core/dag.py` 的校验/调度算法 | 已经过测试，补波次/预算即可 |
| `sysdoctor_core/base.py` 的黑板/回信顺序 | 并发正确性的关键，不能改 |
| `sysdoctor_core/trace2mermaid.py` | 可直接升级为集群 trace 可视化 |
| AIOS 的 `/query` 协议与多后端适配器 | SDK 生态的稳定接口，保留 |
| `sysprobe-rs` | 性能敏感路径，继续用 Rust |

### 6.2 替换

| 现状 | 替换为 | 理由 |
|---|---|---|
| `FIFOScheduler` / `RRScheduler` | `HiveScheduler`（多级队列 + 动态批处理 + 背压） | 现有实现延迟高、无优先级、RR 不可用 |
| `SequentialRouting` / `SmartRouting` | `CapabilityRouter` + `KVRouter` + `CascadeController` | 现有路由对本地多副本无意义 |
| 无界线程池 | 有界执行器 + 令牌桶 | 防止线程爆炸和显存打爆 |
| `requests.post` 无超时 | 带超时/重试/连接池的客户端 | SDK 的硬伤 |
| 进程内四处全局队列 | 可插拔队列（本地 / Redis / NATS） | 支持多进程/多节点 |
| `context_dict` 进程内状态 | 上下文服务（本地缓存 + 可选持久化） | 支持 agent 迁移 |

### 6.3 新增

```
hive/
├── controller/                 # 控制面
│   ├── node_registry.py        # 节点注册/心跳
│   ├── replica_manager.py      # 副本生命周期
│   ├── placement.py            # 放置/扩缩
│   └── api.py                  # 网关（OpenAI 兼容 + 任务 API）
├── kernel/                     # 资源内核
│   ├── scheduler.py            # 多级队列 + 动态批处理
│   ├── admission.py            # 准入/预算/背压
│   ├── router.py               # 能力/KV/负载/成本路由
│   ├── cascade.py              # 级联/自一致性
│   └── kv_index.py             # 前缀索引
├── agent_runtime/              # 协作内核
│   ├── actor.py                # 有界邮箱 Actor
│   ├── dag.py                  # 波次感知 DAG（增强 sysdoctor）
│   ├── context.py              # 上下文分段/压缩
│   ├── memory.py               # 热/冷记忆
│   └── validators.py           # 验证器链
├── cluster/                    # 集群内核
│   ├── node_agent.py           # 节点侧代理
│   ├── kv_transport.py         # 可选：LMCache/NIXL 适配
│   └── health.py               # 健康检查/故障转移
├── bench/                      # 评测
│   ├── workloads.py            # 合成负载
│   ├── slo.py                  # SLO 指标
│   └── ablation.py             # 消融
└── tracing/                    # OTel/JSONL
```

语言分工：

- **Python**：控制面、协作内核、路由策略（迭代快）；
- **Rust**：KV 索引/前缀哈希、trace 聚合、sysprobe、沙箱执行器（性能与安全敏感）；
- **不引入 Go**：连接数量级不够，第三语言不划算。

### 6.4 接口改造（不破坏兼容）

1. **`LLMQuery` 增加字段**（可选，缺省行为不变）：
   - `model_policy`：允许的模型名/adapter；
   - `priority` / `deadline_ms` / `token_budget`；
   - `prefix_hash`（由 SDK 计算）；
   - `idempotency_key`。
2. **`/query` 保持兼容**：老字段照旧，新字段缺省时走"默认模型 + P1 优先级"。
3. **新增 `/v1/tasks`**：提交 DAG（JSON），返回 `task_id`，通过 `/v1/tasks/{id}/events` 流式获取事件。
4. **工具注册**：保留 `registry.py`，新增动态注册接口（`POST /v1/tools`），支持健康检查。
5. **agent 包**：`config.json` 增加 `capabilities`（已有）、`model_policy`、`budget`、`sandbox` 四个可选字段。

---

## 7. 评测与实验设计

### 7.1 指标

**系统指标**

| 指标 | 定义 | 目标 |
|---|---|---|
| Goodput | 满足 SLO 的请求数/秒 | 比 FIFO 基线高 ≥ 2× |
| P99 TTFT | 首 token 延迟 | 交互请求 < 500ms（本地） |
| P99 TPOT | 每 token 输出时间 | 与引擎基线持平或更好 |
| GPU 利用率 | SM 活跃时间占比 | > 70% |
| KV 命中率 | cached_tokens / prompt_tokens | > 50%（agent 负载） |
| 每任务 token | 总 token / 任务 | 比基线低 40% |
| 队列等待 | 入队到出队 | P95 < 100ms |

**质量指标**

| 指标 | 定义 |
|---|---|
| 任务成功率 | 端到端完成且通过验证的比例 |
| 根因准确率 | 与标准答案一致（人工/大模型裁判） |
| 证据丢弃率 | 被验证器剔除的证据占比 |
| JSON 一次合法率 | 首次输出即通过 schema |
| 升级率 | 触发 L3/L4 的任务占比 |
| 人工干预率 | 需要人工确认的任务占比 |

### 7.2 基线

| 编号 | 配置 | 用途 |
|---|---|---|
| B0 | 现有 AIOS FIFO + 单模型 | 现状基线 |
| B1 | 串行执行（`max_parallel=1`） | 并行收益 |
| B2 | 单 agent（所有探针拼接） | 多智能体必要性 |
| B3 | 无验证器 | 验证器收益 |
| B4 | 无前缀缓存 | 缓存收益 |
| B5 | Hive 完整版 | 目标 |

每个场景跑 5 次，报告均值 + 标准差；所有配置固定模型版本、温度、随机种子。

### 7.3 Workload

1. **SysDoctor S1–S8**：磁盘满、CPU 高、内存泄漏、服务崩溃、inode 耗尽、端口冲突、暴力破解、组合故障；
2. **合成负载**：
   - 短问答（< 200 token 输出）：测吞吐；
   - 长上下文（8k 输入）：测 KV/前缀缓存；
   - 工具调用（sysprobe）：测工具链；
   - DAG 任务（4–8 节点）：测协作内核；
3. **混合负载**：70% 短请求 + 20% 长请求 + 10% 后台批处理，测公平性和 SLO。

### 7.4 消融实验

按 5.9 的杠杆逐项开关，记录每项的边际收益；重点回答：

- 前缀缓存对 TTFT 的贡献；
- 动态批处理对吞吐的贡献；
- 验证器对成功率的贡献 vs 额外延迟；
- 投机解码在小模型上的实际加速比；
- 多 LoRA 对角色准确率的影响。

---

## 8. 里程碑与人力

假设 3 人、10 周（可按实际压缩）：

| 阶段 | 周 | 交付 | 验收 |
|---|---|---|---|
| M0 基线 | 1 | 压测脚本 + 基线报告 | 单卡 8B 的 TTFT/TPOT/并发上限有数字 |
| M1 单机调度 | 2–3 | `HiveScheduler` + 准入 + 背压 | 混合负载下 goodput ≥ FIFO 2× |
| M2 模型路由 | 4–5 | 能力/KV/负载路由 + 多 LoRA | 两副本 + 两 adapter 跑通，KV 命中率可观测 |
| M3 协作内核 | 5–6 | Actor + 波次 DAG + 验证器链 | sysdoctor 全角色跑通 S8 |
| M4 集群化 | 7–8 | 节点注册 + 副本管理 + 故障转移 | 两节点压测，单节点故障不影响任务完成 |
| M5 评测加固 | 9–10 | 消融报告 + 文档 + 演示 | B0–B5 全量对比，结论可复现 |

**人力分工**

- A（系统/性能）：调度器、路由、压测、集群；
- B（内核/协议）：网关、SDK 改造、Actor/DAG、trace；
- C（应用/评测）：sysdoctor 角色、提示词、场景、评测与文档。

---

## 9. 风险与对策

| 风险 | 影响 | 对策 |
|---|---|---|
| 单卡 8B 的并发上限远低于预期 | 吞吐目标落空 | M0 先压测；用 `max-num-seqs` + KV block 调优；必要时量化 |
| 多智能体 token 成本失控 | 成本高于收益 | 窄任务 + 批处理 + 级联上限 + 每任务预算 |
| 小模型输出不稳定 | 成功率低 | 约束解码 + 验证器 + 重试 + 关键节点自一致性 |
| KV 感知路由实现复杂 | 延迟不降反升 | 先只做"前缀哈希 + 本地副本"，跨节点后置 |
| 集群控制面成为瓶颈 | 扩展性差 | 无全局锁；副本本地队列；控制面只做决策 |
| 现有 SDK 改造破坏兼容 | 迁移成本高 | 新字段全部可选；`/query` 保持向后兼容 |
| 评测不可复现 | 结论不可信 | 固定模型/温度/种子；录制回放；trace 全量保留 |
| 比赛机器硬件未知 | 部署失败 | 准备 vLLM/Ollama 两套配置；提前确认 GPU/架构/网络 |

---

## 10. 参考资料

### 10.1 项目与论文（A 级）

- AIOS: LLM Agent Operating System — https://arxiv.org/abs/2403.16971（COLM 2025）
- Cerebrum (AIOS SDK) — https://arxiv.org/abs/2503.11444（NAACL 2025）
- MemGPT: Towards LLMs as Operating Systems — https://arxiv.org/abs/2310.08560
- MemOS: A Memory OS for AI System — https://arxiv.org/abs/2507.03724
- S-LoRA / Punica（多 LoRA 服务）— MLSys 2024
- EAGLE-3（投机解码）— 官方实现与论文
- llm-d 架构文档 — https://llm-d.ai
- NVIDIA Dynamo — https://www.nvidia.com/en-us/ai/dynamo/
- vLLM 文档（prefix caching / speculative decoding / LoRA / structured output）— https://docs.vllm.ai
- SGLang 文档（RadixAttention / HiCache）— https://docs.sglang.ai
- LMCache 文档 — https://docs.lmcache.ai
- MCP 规范 2026-07-28 — https://modelcontextprotocol.io/specification/2026-07-28/architecture
- A2A 协议 — https://a2a-protocol.org

### 10.2 工程实践（B 级，需按版本复核）

- Anthropic, "How we built our multi-agent research system"（2025-06）
- "通过推测解码加速 PayPal 的 Commerce Agent"（arXiv 2604.19767，2026-04）
- llm-d 1.0 与 Dynamo 1.0 的公开资料（2026）
- Kubernetes GPU 调度：Volcano / Kueue / MIG / MPS 官方文档
- Agent 沙箱：Firecracker / gVisor 官方文档与 2026 年生产实践总结
- vLLM v0.31+ P/D 分离与 NIXL Connector 文档

### 10.3 二手汇总（C 级，仅作方向）

- 2026 年多智能体系统综述与设计模式文章（阿里云开发者社区、FlowHunt、硅基 AGI 等）
- 本地小模型工具调用实测（2026-03，样本有限）
- 小模型分流/路由的生产经验总结（2026）

### 10.4 本仓库内部资料

- `docs/research/技术方案讨论纪要-2026-10-27.md`：双内核结构的早期结论
- `docs/research/SysDoctor.md`：应用层方案与 AIOS 已知坑
- `docs/INTERFACE.md`：sysprobe 接口契约
- `sysdoctor/sysdoctor_core/`：DAG、总线、证据护栏的实现
- `AIOS/aios/scheduler/`、`AIOS/aios/llm_core/`：现有调度与推理适配器

---

## 附录 A：调研数据摘录（含来源等级）

| 数据 | 来源 | 等级 |
|---|---|---|
| 多智能体比单 agent 高 90.2%，token 约 15× | Anthropic Engineering, 2025-06 | A |
| token 用量解释 BrowseComp 80% 性能方差 | 同上 | A |
| EAGLE-3 在 8B 商务 agent 上吞吐 +22–49%、延迟 −18–33% | arXiv 2604.19767 | B |
| FrugalGPT 最高 98% 成本降低（上界） | FrugalGPT 论文 | A |
| RouteLLM 成本降低 2×+ | LMSYS, 2024 | A |
| MCP 2026-07-28 改为无状态 | MCP 官方规范 | A |
| IBM ACP 于 2025-08 并入 A2A | 公开公告 | B |
| 7B 基座 ~14GB，LoRA 10–80MB | 多 LoRA 实践总结 | B |
| 4B 模型工具调用通过率 97.5%（8 项测试） | 个人实测 2026-03 | C |
| Firecracker 启动 ~125ms、内存 <5MB | AWS 官方/多篇总结 | B |
| gVisor 启动 ~100ms | 生产实践总结 | B |

## 附录 B：术语表

| 术语 | 含义 |
|---|---|
| Goodput | 满足 SLO 的有效吞吐（区别于原始吞吐） |
| TTFT / TPOT | 首 token 延迟 / 每 token 输出时间 |
| Prefix Caching | 复用相同前缀的 KV，跳过重复 prefill |
| P/D 分离 | Prefill 与 Decode 分到不同资源池 |
| LoRA | 低秩适配器，共享基座、按请求切换 |
| 投机解码 | 小模型草稿 + 大模型验证，一次前向接受多个 token |
| Cascade | 先小后大、按置信度升级的调用策略 |
| DAG | 有向无环图，描述子任务依赖 |
| Actor | 有界邮箱 + 状态机的并发单元 |
| KV 命中率 | 命中前缀缓存的 token 占比 |

---

> 下一步（建议）：先做 M0 基线测量，拿到单卡 8B 的真实并发/延迟/显存数据，再评审本提案中的调度参数与目标值。
