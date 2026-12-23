# 基于 AIOS 的多智能体协作方案：SysDoctor（Linux 主机智能巡检与故障诊断）

> **文档状态**：这是早期方案推演和设计长文，保留了当时的分析、代码骨架和扩展设想。当前仓库的真实实现、验证结果和阅读顺序以 `docs/IMPLEMENTATION.md` 为准；本文第 12 章属于扩展方向，不代表已经全部实现。

> 赛题：Linux + AIOS + 端侧大模型（7B/8B），在 AIOS 框架内实现多智能体协作。
> 依据：AIOS 文档与源码（main 分支）、AIOS 论文、多智能体协作综述、OWL 及其论文。出处见[第 13 章 参考资料](#ch13)。
> 标「需验证」的地方，是我在文档和源码里没能确认的细节，开工第一周逐条验证。

## 目录

| 章 | 内容 |
|---|---|
| [概览](#overview) | 一句话方案、赛题要求对照、10 分钟速读、规模估计、术语约定 |
| [第 1 章 前置知识](#ch1) | AIOS 是什么（用 rCore 类比）、多智能体基本概念、小模型的常见毛病 |
| [第 2 章 任务与总体架构](#ch2) | 选题理由、单智能体为什么做不好、架构图、演示场景 |
| [第 3 章 智能体设计](#ch3) | 8 个角色的职责、输入输出格式、提示词样例 |
| [第 4 章 协作流程与依赖调度](#ch4) | DAG、并行波次、自动分配、双向交互、失败重规划、防死锁 |
| [第 5 章 Python + Rust 可行性](#ch5) | 结论、语言分工、集成方式、开发环境、风险 |
| [第 6 章 代码骨架：公共库](#ch6) | 目录结构、LLM 包装层、消息总线、DAG 调度器 |
| [第 7 章 代码骨架：智能体与工具](#ch7) | 智能体基类、分析智能体、Planner 执行逻辑、总控入口、工具封装与注册 |
| [第 8 章 代码骨架：Rust 探针](#ch8) | sysprobe 子命令、磁盘探针、日志模板压缩、命令守卫与单测 |
| [第 9 章 云端开发与本地部署](#ch9) | 模型选择、云端配置、vLLM/Ollama 部署、一致性清单、算力来源 |
| [第 10 章 评测与答辩](#ch10) | 故障注入、指标、基线对比、赛题要求自动检查、演示设计 |
| [第 11 章 开发计划与优化建议](#ch11) | 里程碑、分工、AIOS 已知坑、优化清单、风险表 |
| [第 12 章 跨层故障与内核观测](#ch12) | 扩展章：分层模型、三个架构增量、S9–S16、守卫升级、分档落地 |
| [第 13 章 参考资料](#ch13) | 文档、论文、源码、内核观测链接 |

---

<a id="overview"></a>

## 概览

### 一句话方案

用户用一句话描述服务器问题（例如"网站从昨晚开始很慢，偶尔 502"），系统自动完成：Planner 拆分任务 → 4 个领域分析智能体并行采集和分析（资源、存储、网络、日志）→ Diagnoser 跨领域找根因并写修复方案 → Reviewer 审查证据和命令安全 → Reporter 出报告。

Rust 写系统探针和命令安全守卫，Python 写全部智能体。开发期用云端的 Qwen3-8B，比赛时换成本地部署的同一个模型，代码不变，只改配置文件。

### 赛题要求对照

| 赛题要求 | 方案中的对应设计 | 如何证明 |
|---|---|---|
| ≥4 种可协作的智能体 | 8 个角色，分 5 类：Planner、4 个 Analyst、Diagnoser、Reviewer、Reporter | trace 中的智能体列表 |
| 复杂任务可分解为 ≥4 个可并行子任务 | 资源、存储、网络、日志 4 个分析子任务在同一波次并行 | 甘特图；检查脚本统计最大并发数 |
| 按子任务特性自动分配 | 子任务带能力标签，Dispatcher 按智能体声明的能力匹配 | trace 中的 assign 事件 |
| ≥3 对不同类型智能体双向交互 | Planner⇄Analyst、Reviewer⇄Diagnoser、Planner⇄Reporter 每次运行必然发生；Diagnoser⇄Analyst 按需发生 | 时序图；检查脚本 |
| 满足先后顺序和依赖约束 | 子任务 DAG + 拓扑调度，依赖全部结束才启动 | 检查脚本核对时间戳 |
| 端侧 7B/8B 模型 | Qwen3-8B（关闭思考模式），由 AIOS 内核统一调度 | 内核日志、配置文件 |

### 如果只有 10 分钟

1. 看 [2.4 节](#s2-4)的架构图和 [2.6 节](#s2-6)的演示场景；
2. 看 [4.1 节](#s4-1)的 DAG 图和 [4.3 节](#s4-3)的双向交互表；
3. 看 [5.1 节](#s5-1)的结论；
4. 看 [11.3 节](#s11-3)的"AIOS 已知坑"，这些坑开工前就要知道；
5. 想了解内核侧扩展，看 [12.1 节](#s12-1)的理由和 [12.6 节](#s12-6)的场景矩阵。

### 规模估计

| 部分 | 语言 | 估计行数 |
|---|---|---|
| sysprobe（探针 + 日志压缩 + 守卫） | Rust | 600–800 |
| 公共库（LLM 包装层、总线、DAG、schema、trace） | Python | 500–600 |
| 8 个智能体 + 提示词 | Python | 600–800 |
| 工具封装、故障注入脚本、评测脚本 | Python / Shell | 300–400 |
| 跨层扩展（[第 12 章](#ch12)的 P0 部分，可选） | Rust / Python / Shell | 650–900 |
| **合计** | | **约 2000–2600 行**（不含扩展）；含扩展约 2650–3500 行 |

AIOS 内核和 Cerebrum SDK 基本不用改。可能的改动只有两处：在 Cerebrum 的本地工具注册表里加一行（见 [7.6 节](#s7-6)）；如果验证发现内核没有把温度参数传给模型，在内核里补两行（见 [11.3 节](#s11-3)第 1 条）。

### 术语约定

- **智能体（agent）**：一个 AIOS agent 包（`entry.py` + `config.json`），有自己的名字、提示词、工具和输入输出格式；
- **子任务（subtask）**：DAG 中的一个节点，由一个智能体执行；
- **波次（wave）**：DAG 中同一层、可以同时执行的一组子任务；
- **证据 ID**：sysprobe 输出中每条数据的编号（如 `disk:/var`、`log:t3`），智能体引用证据时必须用它；
- **trace**：每次运行记录的事件日志 `trace.jsonl`，时序图、甘特图和赛题要求检查都从它生成。

---

<a id="ch1"></a>

## 第 1 章 前置知识

### 1.1 AIOS 是什么：用 rCore 来类比

AIOS 把"大模型"当成一种稀缺的计算资源，像操作系统管理 CPU 一样管理它。可以这样对照 rCore：

| rCore | AIOS |
|---|---|
| 用户程序 | 智能体（agent） |
| 系统调用 `sys_write` 等 | Cerebrum SDK 的 `llm_chat`、`call_tool` 等函数 |
| `ecall` 陷入内核 | SDK 发 HTTP 请求到内核的 `/query` 接口 |
| 任务调度器 `TaskManager` | AIOS 的 FIFO / RR 调度器 |
| CPU 核 | LLM core（一个模型实例就是一个"核"） |
| 文件系统 | 存储管理器（带版本和回滚） |

要注意两点：

- AIOS 内核**不是**真正的 Linux 内核模块，它是一个跑在 Linux 上的 Python 服务（FastAPI，默认端口 8000），只支持 Python 3.10 和 3.11；
- 论文的核心论点：多个智能体共用一个模型时，由内核统一排队，比各自直接调用模型更好。论文在单张 24GB 显卡上用 Llama-3.1-8B 和 Mistral-7B 测试，吞吐最高提升 2.1 倍。这个设定和赛题的"端侧 7B/8B"正好一致。

### 1.2 一次 LLM 调用的完整路径

```
智能体代码 (Python)
   │  llm_chat(agent_name, messages)
   ▼
Cerebrum SDK ── 打包成 LLMQuery ── HTTP POST ──▶ AIOS 内核 /query
                                                      │
                                       放进 LLM 队列（按 agent_name 区分）
                                                      │
                               FIFO 调度器：每隔 1 秒取出一批请求
                                                      │
                               LLM 适配器：线程池并发发给模型服务
                                                      │
                     vLLM / Ollama / 云端 API ◀──────┘
```

工具调用（`call_tool`）、记忆、存储走另外三个队列，这三个队列都是一个接一个处理的。

### 1.3 一个 AIOS 智能体长什么样

```
author/agent_name/
├── entry.py               # 智能体类，必须有 run(self, task_input) 方法
├── config.json            # 名字、描述、作者、版本、入口类名
└── meta_requirements.txt  # 额外的 Python 依赖（可选）
```

运行方式：`run-agent --mode local --agent_path <目录> --task "..."`。这个命令在**客户端进程里**加载智能体类并调用 `run()`，只有调用 LLM、工具、记忆、存储时才发请求给内核。

这给了本方案一个关键做法：写一个总控智能体 SysDoctor，在它的 `run()` 里用线程启动 8 个子智能体。每个子智能体用自己的 `agent_name` 调用内核，内核就把它们当作 8 个独立的智能体来调度。

### 1.4 多智能体的几个基本概念

**协作结构**（综述的分类）：

```
中心化（星形）        去中心化（点对点）       分层
      Hub                A ── B              Planner
    ／ │ ＼              │ ╲  │            ／   │   ＼
   A   B   C             C ── D          A     B     C
```

本方案用**分层结构**，与 OWL 的 Workforce（Planner + Coordinator + Workers）同类。理由：7B 模型适合做边界清楚的小事，层次结构能把大问题切成小问题。

**协作策略**：

- 基于规则：按预设规则交互，可预测、好调试；
- 基于角色：每个智能体负责一块；
- 基于模型：智能体在不确定环境中做概率推断，开销大。

本方案用"**角色分工 + 规则约束**"。7B 模型自由发挥的空间越大，输出越不稳定。

**任务 DAG**：子任务和依赖关系构成有向无环图。拓扑排序后，同一层的节点没有相互依赖，可以并行执行。可以把它想成 `make -j` 编译：互不依赖的文件并行编译，链接要等全部编译完。

**消息传递和黑板**：消息传递像管道通信，点对点收发；黑板像共享内存，大家把结果写到一个公共区域。本方案两者都用：子任务结果写黑板，追问和审查走消息。

### 1.5 7B/8B 小模型的常见毛病和对策

| 毛病 | 对策 |
|---|---|
| 长指令记不住，规则一多就漏 | 每个智能体只做一件事，系统提示词控制在 400 字以内 |
| 有效上下文比标称的短 | Rust 先把原始数据压缩成摘要，每次调用输入控制在 3k token 以内 |
| JSON 格式不稳 | JSON 模式 + pydantic 校验 + 带错误信息重试；比赛时用 vLLM 约束解码 |
| 不会可靠地选择和调用工具 | 工具由代码固定调用，模型只解读工具的结果 |
| 编造证据 | 要求引用证据 ID，代码检查 ID 是否存在，不存在就丢弃该条结论 |
| 多轮对话不收敛 | 每种交互设轮数上限，到上限按规则收尾 |
| Qwen3 默认先"思考"，又慢又占 token | 关闭思考模式（见[第 9 章](#ch9)） |

OWL 论文的数据也支持这个方向：在 GAIA 上，把 Planner 换成开源模型时，Planner 的能力是主要瓶颈（Qwen2.5-32B 当 Planner 只有 36.36%，GPT-4o 当 Planner 是 60.61%）。所以本方案把 Planner 的工作压缩成"从固定菜单里做选择题"，DAG 的结构由代码生成。

---

<a id="ch2"></a>

## 第 2 章 任务与总体架构

### 2.1 任务定义

**任务**：Linux 主机智能巡检与故障诊断（项目名 SysDoctor）。

- **输入**：一句自然语言，描述问题或要求，例如"网站从昨晚开始很慢，偶尔 502，帮我查一下"；
- **输出**：一个运行目录，包含
  - `report.md`：问题清单（严重度、证据）、根因、修复方案（每条命令附风险等级和审查结论）；
  - `trace.jsonl`：全部事件日志；
  - `sequence.md`、`gantt.md`：由 trace 自动生成的时序图和甘特图（Mermaid）。
- **默认只读**：系统只采集和分析，修复命令只给建议不执行。真正执行作为扩展，必须人工确认，并且只在测试虚拟机里做。

### 2.2 为什么选这个任务

| 候选任务 | 与 OS 赛题的关联 | 依赖外网 | 能否量化评测 | 对小模型是否友好 |
|---|---|---|---|---|
| **Linux 巡检诊断（本方案）** | 强 | 不依赖 | 能，人为注入故障，有标准答案 | 友好，Rust 先把数据压缩好 |
| 代码仓库体检 | 弱 | 不依赖 | 一般 | 一般，代码上下文长 |
| 旅行规划 | 无 | 依赖搜索 | 难 | 差，搜索结果噪声大 |
| 学术综述 | 无 | 依赖搜索 | 难 | 差，长文阅读超出 7B 能力 |

另外，"数据不出本机"本身就是端侧模型的理由：服务器日志里有 IP、用户名、业务信息，不适合发给云端。

<a id="s2-3"></a>

### 2.3 为什么单智能体做不好

答辩时要把这一点讲清楚，并用数据支撑（见 [10.3 节](#s10-3)的基线对比）。

1. **上下文装不下**：一台机器的进程表、挂载点、连接表和几万行日志，远超 7B 模型的有效上下文。必须按领域拆给多个分析者，每个只看压缩后的 1–2k token；
2. **权限要隔离**：分析者只读；修复命令必须经过 Reviewer 和守卫。一个智能体既写方案又批准方案，等于没有审查。这对应操作系统的最小权限原则；
3. **需要独立的检查者**：同一个模型、同一段上下文，很难发现自己的错误。Reviewer 用不同的提示词，再加上代码规则，专门查编造的证据和危险命令；
4. **可以并行**：4 个领域的分析互不依赖。vLLM 的连续批处理能让几个请求同时生成，实际加速多少要实测；
5. **观测通道不同**：内核侧的问题（`D` 状态卡死、soft lockup、slab 增长）用户态根本采不到，需要专门的内核采集通道和新角色，见[第 12 章](#ch12)。这一条不是"效率问题"，是"做不了"。

综述提醒过：设计不好的多智能体系统，可能还不如写好提示词的单智能体。所以要做对比实验，并如实报告结果。

<a id="s2-4"></a>

### 2.4 总体架构

```
┌──────────────────────── 应用层：AIOS 智能体（Python）────────────────────────┐
│ SysDoctor 总控智能体（run-agent 启动）：建总线和黑板，启动下面 8 个智能体的线程 │
│                                                                                 │
│                          ┌──────────── Planner ────────────┐                    │
│               派发/重规划│        自动分配(Dispatcher)     │检查报告            │
│        ┌─────────┬───────┴─┬──────────┐               │  ▼                    │
│   Resource   Storage    Network     Log              Reporter                 │
│   Analyst    Analyst    Analyst     Analyst             ▲                     │
│        └─────────┴────┬────┴──────────┘                  │                     │
│                       ▼   ▲追问                          │                     │
│                   Diagnoser ⇄ Reviewer ─────────────────┘                     │
│                                                                                 │
│   消息总线 Bus（收件箱 + ask/reply）    黑板 Board（子任务结果）    trace.jsonl   │
└──────────────┬─────────────────────────────────────────┬──────────────────────┘
               │ Cerebrum SDK：llm_chat / call_tool      │
┌──────────────▼──────────── AIOS 内核（Python，不改）───▼──────────────────────┐
│   FIFO 调度器 → LLM core（Qwen3-8B）       工具管理器 → sysprobe 工具封装      │
└──────────────┬─────────────────────────────────────────┬──────────────────────┘
               ▼                                         ▼
   vLLM / Ollama / 云端 API                 sysprobe（Rust 二进制）：读 /proc、
                                            /sys、statvfs、journalctl；守卫
```

### 2.5 数据怎么流动

1. SysDoctor 先调 `sysprobe brief`，拿到主机概况（主机名、内核、负载、内存、最满的分区），约 200 token；
2. **Planner** 读用户的话和概况，从能力菜单里选分析子任务，并给每个子任务写一句关注点；
3. **Dispatcher**（代码）按能力标签把子任务分给对应的 Analyst；
4. **4 个 Analyst 并行**：各自调用 sysprobe 的一个子命令，读压缩后的 JSON，输出"发现"列表；
5. **Diagnoser** 读全部发现。代码先算出候选关联（同一个 PID、端口、挂载点、服务名出现在多个领域），模型只负责确认根因、写修复方案。证据不够时追问某个 Analyst；
6. **Reviewer**：代码检查证据 ID 是否存在、每条命令过守卫；模型判断方案是否对症。不通过就打回给 Diagnoser 修改；
7. **Reporter** 用模板拼报告，模型只写开头的摘要。**Planner** 检查报告是否回答了用户的原始问题，缺了就让 Reporter 补。

<a id="s2-6"></a>

### 2.6 演示场景（组合故障）

故障注入：一个测试服务的日志级别被改成 DEBUG，日志写满 `/var` 分区，服务写文件失败后反复崩溃重启。

| 步骤 | 谁 | 做了什么 |
|---|---|---|
| 1 | StorageAnalyst | 发现 `/var` 使用率 99%，证据 `disk:/var` |
| 2 | LogAnalyst | 发现模板"No space left on device"出现 5321 次，证据 `log:t1` |
| 3 | ResourceAnalyst | 发现 `demo-svc` 在 1 小时内重启 37 次 |
| 4 | Diagnoser | 候选关联：`/var` 同时出现在磁盘和日志的证据里。追问 StorageAnalyst："/var 下哪个目录最大？"回答：`/var/log/demo` 占 18G |
| 5 | Diagnoser | 根因："DEBUG 日志写满 /var，导致服务写失败崩溃"。方案含 `rm -rf /var/log/*` |
| 6 | Reviewer | 守卫判定该命令为 confirm（递归删除）。Reviewer 认为范围过大，会删掉系统日志，打回 |
| 7 | Diagnoser | 改为：`journalctl --vacuum-size=500M`；只清理 `/var/log/demo` 下 7 天前的文件；把日志级别改回 INFO；重启服务 |
| 8 | Reviewer | 通过，每条命令标注"需人工确认" |
| 9 | Reporter / Planner | 生成报告；Planner 检查报告解释了"为什么 502"，通过 |

---

<a id="ch3"></a>

## 第 3 章 智能体设计

<a id="s3-1"></a>

### 3.1 角色总表

| 角色 | 类别 | 用 LLM 做什么 | 工具 | 温度 | 能力标签 |
|---|---|---|---|---|---|
| Planner | 规划 | 选分析子任务、写关注点；失败时重规划；检查报告是否答题 | 无 | 0.1 | `plan` |
| ResourceAnalyst | 分析 | 解读 CPU、内存、进程的异常 | `sysprobe resource` | 0.3 | `cpu_mem` |
| StorageAnalyst | 分析 | 解读磁盘空间、inode、IO 的异常 | `sysprobe disk` | 0.3 | `disk` |
| NetworkAnalyst | 分析 | 解读端口、连接状态的异常 | `sysprobe net` | 0.3 | `network` |
| LogAnalyst | 分析 | 解读日志模板中的错误 | `sysprobe log` | 0.3 | `log` |
| Diagnoser | 诊断 | 跨领域确认根因，写修复方案，必要时追问 | 无 | 0.3 | `diagnose` |
| Reviewer | 审查 | 判断方案是否对症（证据和命令安全由代码检查） | `sysprobe guard` | 0.0 | `review` |
| Reporter | 报告 | 只写报告开头的摘要，其余用模板填 | 无 | 0.5 | `report` |
| Executor（扩展） | 执行 | 不用 LLM，只执行审查通过且人工确认的命令 | 白名单执行器 | — | `execute` |

4 个 Analyst 共用一个基类，区别只在工具子命令、提示词和能力标签。按类别算是 5 类，按角色算是 8 种，两种算法都满足"≥4 种"。

[第 12 章](#ch12)另外定义了一个**可选**的 KernelAnalyst（能力标签 `kernel`，默认关闭），专门解读内核日志和进程内核栈。它不计入上表的 8 个角色；启用后波次 2 变成 5 个并行子任务，见 [12.4.4 节](#s12-4-4)。

### 3.2 智能体声明自己的能力

每个智能体是一个标准的 AIOS agent 包。在 `config.json` 里加一个 `capabilities` 字段，供 Dispatcher 读取：

```json
{
  "name": "storage_analyst",
  "description": ["分析磁盘空间、inode 和 IO 问题"],
  "tools": ["sysdoctor/sysprobe"],
  "meta": {"author": "sysdoctor", "version": "0.1.0", "license": "MIT"},
  "build": {"entry": "entry.py", "module": "StorageAnalyst"},
  "capabilities": ["disk"]
}
```

`capabilities` 是我们加的字段。需验证：Cerebrum 加载 config.json 时不会因为多出的字段报错。

<a id="s3-3"></a>

### 3.3 输入输出格式

所有 JSON 的键用英文，值用中文。代码用 pydantic 校验（见[第 6 章](#ch6)）。

**Planner → 计划**（`capability` 只能取 4 个分析能力之一，诊断、报告节点由代码追加）：

```json
{"subtasks": [
  {"id": "t_disk", "capability": "disk", "focus": "重点看 /var 分区和日志目录", "depends_on": []}
]}
```

**Analyst → 发现**（`status`：`ok` / `need_info` / `failed`）：

```json
{"status": "ok",
 "findings": [{"title": "/var 分区几乎写满", "severity": "high",
               "evidence": ["disk:/var"], "detail": "使用率 99%，剩余 0.2G"}],
 "need": ""}
```

**Diagnoser → 诊断**（`ask` 非空表示要追问，由代码转给对应能力的 Analyst）：

```json
{"root_causes": [{"id": "rc1", "summary": "DEBUG 日志写满 /var，服务写失败后崩溃",
                  "findings": ["t_disk#0", "t_log#0"], "confidence": 0.8}],
 "actions": [{"cmd": "journalctl --vacuum-size=500M", "purpose": "清理旧日志", "for": "rc1"}],
 "ask": null}
```

追问时 `ask` 写成 `{"capability": "disk", "target": "disk:/var", "question": "/var 下哪个目录最大？"}`。`target` 是一个已有的证据 ID，Analyst 据此让 sysprobe 进入细节模式（见[第 7 章](#ch7)）。

**Reviewer → 裁定**：

```json
{"verdict": "revise",
 "issues": [{"target": "actions[0]", "problem": "删除范围过大，会删掉系统日志", "suggest": "按大小或时间清理"}]}
```

### 3.4 各角色要点

**Planner**

- 只做选择题：从 4 个能力里选，每项写一句关注点。不决定谁来执行，不生成诊断和报告节点；
- 输出不合法时带错误信息重试 1 次，仍不合法就用默认计划（4 个全选，关注点为空）；
- 重规划：收到 `need_info` 或 `failed` 后，根据原因修改关注点或参数，再派发 1 次；
- 检查报告：读用户原话和报告摘要，输出 `{"answered": true, "missing": ""}`。

**Analyst（4 个）**

- 由代码固定调用自己的 sysprobe 子命令，模型不选工具；
- sysprobe 已经按阈值标出了异常项（`anomalies`），模型只负责解释、排序、合并，最多 5 条；
- 每条发现必须引用证据 ID。代码检查 ID 是否在探针数据中，不在就丢弃该条；
- 收到追问时，带追问参数再调一次 sysprobe，回答 `{"answer": "...", "evidence": [...]}`。

**Diagnoser**

- 输入：全部发现（最多 20 条）+ 代码算出的候选关联（如"`/var` 同时出现在 t_disk 和 t_log 的证据里"）；
- 模型确认或否定候选关联，写根因和方案。小模型做判断题比在 20 条里自己找关系更准；
- 最多追问 2 次；写完交回 Planner；
- 审查阶段（T7）收到 Reviewer 的 `revise` 时按意见出修改版，最多 2 轮；收到 `approve` 时由代码合并 Reviewer 的标注生成定稿，不调用 LLM。

**Reviewer**

- 第 1 步全用代码：证据 ID 是否存在；每条命令调 `sysprobe guard` 分级（`safe` / `confirm` / `deny`），`deny` 直接记为问题；
- 第 2 步才用模型：方案是否对应根因，有没有答非所问；
- 第 2 轮仍不通过时：删掉 `deny` 的命令，其余标注"未通过审查，需人工判断"，流程继续；
- 扩展：对置信度低于 0.5 的根因，向相关 Analyst 核实证据。

**Reporter**

- 问题表、根因、命令和风险等级全部由模板生成，模型只写 3–5 句摘要；
- Planner 指出缺什么时，补充 1 次。

### 3.5 提示词样例

**StorageAnalyst 系统提示词**：

```
你是磁盘分析员。只根据【探针数据】判断，不要编造数据。
任务：找出磁盘空间、inode、IO 方面的问题。
规则：
1. 最多 5 条发现，按严重度从高到低排列。
2. 每条发现的 evidence 只能填【探针数据】中出现过的 id。
3. severity 只能是 high、medium、low。
4. 没有问题就返回空的 findings。
5. 数据不足以判断时，status 填 need_info，need 写明还缺什么。
只输出一个 JSON 对象，格式：
{"status":"ok","findings":[{"title":"...","severity":"high","evidence":["disk:/var"],"detail":"..."}],"need":""}
```

**对应的用户消息**：

```
【关注点】重点看 /var 分区和日志目录
【探针数据】
{"mounts":[{"id":"disk:/var","mount":"/var","use_pct":99.1,"inode_pct":12.0,"avail_gb":0.2}],
 "anomalies":["disk:/var"]}
```

**Planner 系统提示词**：

```
你是运维任务规划员。根据用户的问题和主机概况，选择要做的分析。
可选能力（只能从中选）：
- cpu_mem：CPU、内存、进程、服务重启
- disk：磁盘空间、inode、IO
- network：端口、连接、监听
- log：系统日志和服务日志里的错误
规则：
1. 至少选 1 个。问题描述模糊，或涉及"慢、崩溃、报错、502"时，4 个全选。
2. 每个子任务写一句 focus，说明重点看什么，要结合主机概况。
3. depends_on 一般为空。只有某项分析必须用到另一项的结果时才填。
只输出 JSON：{"subtasks":[{"id":"t_disk","capability":"disk","focus":"...","depends_on":[]}]}
```

问题范围很窄时（如"只看磁盘"），Planner 只选 1–2 个是合理的行为。演示和评测用宽泛的问题，保证 4 个子任务并行。

---

<a id="ch4"></a>

## 第 4 章 协作流程与依赖调度

<a id="s4-1"></a>

### 4.1 默认 DAG 与执行波次

```
波次 0   [T0 brief]                     代码调用 sysprobe brief，不经 LLM
             │
波次 1   [T1 plan]                      Planner 选分析子任务
             │
波次 2   [T2 cpu_mem] [T3 disk] [T4 network] [T5 log]    4 个 Analyst 并行
             └───────────┴─────┬─────┴───────────┘
波次 3                   [T6 diagnose]   Diagnoser（可追问 Analyst）
                               │
波次 4                   [T7 review]     Reviewer ⇄ Diagnoser，最多 2 轮
                               │
波次 5                   [T8 report]     Reporter ⇄ Planner，最多补充 1 次
```

规则：

- T2–T5 的数量由 Planner 决定；T6–T8 由代码固定追加，T6 依赖全部分析子任务；
- T6 是汇合节点：所有上游进入终态（成功、失败、跳过）才启动。成功数少于 2 时诊断失败，报告里写明"未覆盖范围"；
- Planner 可以给分析子任务之间加依赖，例如"日志分析依赖资源分析找到的可疑进程名"。代码用 Kahn 算法检查无环、依赖存在、能力合法。

**为什么按波次调度**：AIOS 的 FIFO 调度器每隔 1 秒收一批 LLM 请求，整批发给模型，等整批返回后才收下一批（按源码阅读，需实测确认）。同一波次的 4 个请求会落进同一批，一起送给 vLLM 做连续批处理；如果请求零散到达，后到的要等前一批全部结束。

### 4.2 自动分配（Dispatcher）

- **子任务的特性**：能力标签 `capability`（必需），由它推出要用的工具；
- **智能体的能力**：在 `config.json` 的 `capabilities` 字段声明（见[第 3 章](#ch3)）；
- **分配算法**（代码，确定性）：
  1. 候选 = 声明了该能力的智能体；
  2. 候选有多个时（例如部署了两个 LogAnalyst），选当前排队任务最少的；
  3. 没有候选：交给 Planner 重规划，只能从已注册的能力里重选；仍没有就跳过，并写进报告；
  4. 每次分配写一条 trace：`{"ev":"assign","task":"t_disk","agent":"storage_analyst","reason":"capability=disk"}`。

**为什么分配不用 LLM**：OWL 的 Coordinator 用 LLM 输出 `{"assignee_id": ...}`，背后是 GPT-4o 级别的模型。8B 模型分错一次，整条链就错了；按标签匹配不会出错。智能的部分放在 Planner：它根据用户的问题决定做哪几项分析、各自关注什么。

<a id="s4-3"></a>

### 4.3 双向交互

| 编号 | 智能体对 | 发起方 → 接收方 | 回复 | 何时发生 | 轮数上限 |
|---|---|---|---|---|---|
| P1 | Planner ⇄ Analyst | `task`（子任务 + 关注点） | 发现 / `need_info` / `failed`；之后 Planner 重规划再派发 | 每次运行 | 重派 1 次 |
| P2 | Diagnoser ⇄ Analyst | `ask`（追问） | 补充证据 | 证据不够时 | 2 次 |
| P3 | Reviewer ⇄ Diagnoser | `revise` 或 `approve`（带意见） | 修改版或定稿 | 每次运行 | 2 轮 |
| P4 | Planner ⇄ Reporter | `task`，之后可能 `supplement` | 草稿、补充版 | 每次运行 | 补充 1 次 |
| P5（扩展） | Reviewer ⇄ Analyst | `verify`（核实证据） | 核实结果 | 根因置信度 < 0.5 时 | 1 次 |

P3 在审查一次通过时也是双向的：诊断文档只有 Diagnoser 能改（职责分离），所以 Reviewer 无论通过与否都把裁定和标注发给 Diagnoser，由 Diagnoser 生成定稿。通过时定稿由代码合并标注，不调用 LLM。

P1、P3、P4 每次运行都会发生，已经满足"≥3 对"。评测场景要设计成能触发 P2（见[第 10 章](#ch10)）。

### 4.4 典型运行的时序图（示意）

```mermaid
sequenceDiagram
    participant P as Planner
    participant R as ResourceAnalyst
    participant S as StorageAnalyst
    participant N as NetworkAnalyst
    participant L as LogAnalyst
    participant D as Diagnoser
    participant V as Reviewer
    participant W as Reporter
    par 波次 2 并行
        P->>R: task(cpu_mem)
    and
        P->>S: task(disk)
    and
        P->>N: task(network)
    and
        P->>L: task(log)
    end
    R-->>P: findings
    S-->>P: findings
    L-->>P: findings
    N-->>P: need_info（需要可疑进程的 PID）
    P->>N: task(network, pid=4242)（重规划后再派发）
    N-->>P: findings
    P->>D: task(diagnose)
    D->>S: ask（/var 下哪个目录最大？）
    S-->>D: answer
    D-->>P: diagnosis v1
    P->>V: task(review)
    V->>D: revise（删除范围过大）
    D-->>V: diagnosis v2
    V->>D: approve（标注：需人工确认）
    D-->>V: final
    V-->>P: review done
    P->>W: task(report)
    W-->>P: draft
    opt 报告缺内容
        P->>W: supplement
        W-->>P: final report
    end
```

NetworkAnalyst 的 `need_info` 分支出现在端口冲突场景（[10.1 节](#s10-1)中的 S6），磁盘写满场景里没有这一步。实际运行时，这张图由 `trace2mermaid.py` 从 trace 自动生成。

### 4.5 失败处理与重规划

| 情况 | 处理 |
|---|---|
| 输出不是合法 JSON 或不符合 schema | 带错误信息重试，最多 2 次 |
| 调用超时（默认 120 秒） | 重试 1 次，仍超时记为 failed |
| Analyst 返回 `need_info` / `failed` | Planner 重规划，三选一：`retry`（改关注点或参数）、`wait`（等另一个子任务的结果，动态加依赖）、`give_up` |
| 重规划后仍失败 | 记为 failed，下游照常运行，报告写"未覆盖范围" |
| 交互轮数到上限 | 按规则收尾，例如 Reviewer 第 2 轮仍不通过：删掉 `deny` 的命令，其余标注需人工判断 |

这和 OWL 的做法一致：Worker 自己报告失败原因，Planner 据此重规划，重规划次数有上限（OWL 默认 2）。

`wait` 的实现：节点不在线程里阻塞等待，而是退回"待执行"，调度器加上新依赖（重新做无环检查），依赖完成后再排队。这样不会占住线程池。

<a id="s4-6"></a>

### 4.6 防死锁

用操作系统的死锁理论来看：死锁需要"循环等待"，本方案规定等待只能沿固定方向，从结构上排除了环。

1. **ask 的方向固定**：Planner → Reviewer → Diagnoser → Analyst，以及 Planner → Reporter、Reviewer → Analyst。Analyst 和 Reporter 只回复，从不 ask。等待关系构成一个 DAG，不可能成环。这和"按固定顺序加锁"是同一个思路；
2. **被 ask 的一方此时空闲**：汇合节点要等上游全部结束才启动，所以 Diagnoser 追问时 Analyst 的线程已经空闲；
3. **超时兜底**：每个 ask 都有超时，超时按失败处理；
4. **动态依赖不阻塞线程**：见上一节的 `wait`。

### 4.7 依赖约束的四层保证

1. **计划阶段**：Kahn 算法检查无环、依赖存在、能力合法；不合法就让 Planner 改一次，仍不合法用默认计划；
2. **执行阶段**：节点只在所有依赖进入终态后才排队；必需的依赖失败，下游跳过；
3. **数据阶段**：下游只读依赖写到黑板上的结果，看不到无关数据，这也控制了上下文长度；
4. **事后验证**：`check_requirements.py` 逐条核对"每个子任务的开始时间晚于它所有依赖的结束时间"。

---

<a id="ch5"></a>

## 第 5 章 Python + Rust 可行性

<a id="s5-1"></a>

### 5.1 结论

**可行，前提是分工得当**：智能体全部用 Python 写；Rust 只做系统探针、日志压缩和命令安全守卫，编译成一个独立的二进制 `sysprobe`，Python 通过子进程调用它，用 JSON 交换数据。调度器、消息总线也用 Python。AIOS 内核用官方的 Python 版本，不改写。

### 5.2 为什么智能体层只能用 Python

- AIOS 内核和 Cerebrum SDK 都是 Python，只支持 3.10 和 3.11；
- `run-agent` 加载的是 Python 类（`entry.py` 里的 `run()` 方法）；
- 赛题要求"使用 AIOS-Agent SDK"。用 Rust 写智能体，就只能绕过 SDK 直接发 HTTP，评委可能认为没有用 SDK；
- AIOS 仓库里有一个 `aios-rs/` 目录，README 原话是"早期实验性的 Rust 脚手架"，"还没有达到功能对等"，里面是 trait 定义和占位实现（如 `NoopScheduler`、`EchoLLM`）。拿它当内核风险太大。

### 5.3 模块和语言

| 模块 | 语言 | 理由 |
|---|---|---|
| 8 个智能体、提示词 | Python | SDK 的要求 |
| 消息总线、DAG 调度、LLM 包装层 | Python | 瓶颈在模型推理（秒级），调度用 Rust 没有收益，反而要处理跨语言调试 |
| 系统探针 `sysprobe resource/disk/net` | **Rust** | 解析 `/proc`、`/sys` 快且内存安全；静态编译，部署只拷一个文件；把原始数据压成几百 token 的 JSON |
| 日志模板压缩 `sysprobe log` | **Rust** | 几十万行日志做正则归一化和计数，这是整个系统里真正吃 CPU 的地方 |
| 命令安全守卫 `sysprobe guard` | **Rust** | 规则确定、可以写单元测试；和探针放在同一个二进制里 |
| AIOS 内核 | Python（不改） | 官方版本 |
| 白名单执行器（扩展） | Rust | 带超时、参数白名单的执行 |

答辩时可以这样讲 Rust 的价值：**确定性的工作交给 Rust**（采集、压缩、按阈值判异常、安全检查），**不确定的判断交给模型**。模型的输入变小了，出错的机会也少了。用数字说话：例如"日志从 12 万行压成 15 个模板，约 600 token"（用实测数据替换）。

### 5.4 三种集成方式对比

| 方式 | 优点 | 缺点 | 结论 |
|---|---|---|---|
| **子进程 + JSON** | 最简单；两种语言完全解耦；Rust 崩溃不会带崩 Python；可以单独测试 | 每次调用有毫秒级的进程启动开销 | **推荐**。比起模型的秒级延迟，这点开销可以忽略 |
| PyO3 扩展（maturin） | 进程内调用，没有启动开销 | 要为 Python 3.10/3.11 分别编 wheel；Rust 里 panic 会影响 Python 进程；调试难 | 不需要 |
| Rust HTTP 微服务 | 可以常驻、远程调用 | 多一个服务要管；端口、启停、健康检查 | 没必要 |

子进程调用的安全要求：

- 用参数列表调用（`subprocess.run([bin, sub, "--since", "2h"])`），**不用 `shell=True`**，不拼接字符串；
- 子命令和参数名走白名单，参数值做格式检查；
- 设超时；
- 工具的 `run()` 用 `try/except` 包住全部逻辑，出错时返回错误 JSON，**不要让异常抛出去**。原因见 [11.3 节](#s11-3)第 5 条：抛异常会让内核的工具管理器以为这个工具一直在运行，之后对它的调用全部被跳过。

### 5.5 开发环境

```
Windows 队员 ──▶ WSL2（Ubuntu 22.04/24.04）或虚拟机
                   ├── Python 3.11（用 uv 或 conda 固定版本，系统自带的 Python 可能是 3.12）
                   ├── AIOS 内核 + Cerebrum（固定 commit）
                   └── Rust 工具链（rustup）+ musl 目标
```

- sysprobe 读的是 Linux 的 `/proc`，Windows 上不能直接运行，必须用 WSL2 或虚拟机；
- WSL2 里要用 `journalctl`，需要在 `/etc/wsl.conf` 里打开 systemd（`[boot] systemd=true`）；
- 故障注入要用虚拟机，不要在自己的电脑上做；
- **录制/回放**：sysprobe 支持 `--record <目录>`，把一次采集的输出存成 JSON；工具封装支持回放模式，直接读这些 JSON。这样：
  - 只需要在虚拟机里注入一次故障，之后调提示词时反复回放；
  - 没有 Linux 环境的队员也能开发智能体；
  - 评测可以复现，同一份输入跑多次，只比较模型和协作逻辑的差异。

静态编译，拷到任何 x86_64 Linux 上都能运行：

```bash
rustup target add x86_64-unknown-linux-musl
cargo build --release --target x86_64-unknown-linux-musl
```

### 5.6 风险和对策

| 风险 | 对策 |
|---|---|
| 队员 Rust 不熟 | Rust 部分控制在 600–800 行，只用常见的库（clap、serde_json、regex、nix）；不写 unsafe、不写 async |
| 比赛机器上没有 Rust 工具链 | 提前编好静态二进制，随项目一起拷过去 |
| 比赛机器是 ARM（如端侧开发板） | 提前问清楚；准备 `aarch64-unknown-linux-musl` 交叉编译，并实测一次 |
| 依赖库版本变化导致 API 不同 | 提交 `Cargo.lock`；能直接读 `/proc` 的就不引入额外的库 |
| sysprobe 出问题拖累整体进度 | 先定好 JSON 输出格式；Rust 没写完时，Python 侧先用手写的 fixture 开发 |

---

<a id="ch6"></a>

## 第 6 章 代码骨架：公共库

下面的代码是骨架，用来说明结构和关键做法，没有编译运行过。涉及 AIOS/Cerebrum 内部接口的地方，开工时以固定版本的源码为准。

### 6.1 目录结构

```
sysdoctor/
├── pyproject.toml          # pip install -e . 之后，每个智能体都能 import sysdoctor_core
├── profiles/               # AIOS 配置：cloud.yaml / vllm.yaml / ollama.yaml（见第 9 章）
├── sysdoctor_core/
│   ├── llm.py              # LLM 包装层：温度、超时、并发上限、JSON 校验重试
│   ├── bus.py              # 消息总线 + 黑板 + trace
│   ├── dag.py              # 计划校验 + 依赖调度
│   ├── base.py             # 智能体基类、Analyst 基类（见第 7 章）
│   ├── schemas.py          # pydantic 模型：Plan、Findings、Diagnosis、Review 等
│   └── trace2mermaid.py    # trace → 时序图、甘特图
├── agents/                 # 每个子目录是一个标准 AIOS agent 包（entry.py + config.json）
│   ├── sysdoctor/          # 总控，run-agent 的入口
│   ├── planner/ resource_analyst/ storage_analyst/ network_analyst/ log_analyst/
│   └── diagnoser/ reviewer/ reporter/
├── prompts/                # 每个角色一个 .txt
├── tools/sysprobe/         # AIOS 工具封装，调用 Rust 二进制（见第 7 章）
├── sysprobe-rs/            # Rust 源码（见第 8 章）
├── scenarios/              # 故障注入脚本 + 标准答案（见第 10 章）
└── eval/                   # run_eval.py、check_requirements.py、baseline_single.py
```

### 6.2 `schemas.py`：输出格式

pydantic 模型有两个用途：校验模型的输出；本地 vLLM 部署时生成 JSON Schema 做约束解码。

```python
from typing import Literal
from pydantic import BaseModel, Field

Cap = Literal["cpu_mem", "disk", "network", "log"]

class Subtask(BaseModel):
    id: str
    capability: Cap
    focus: str = ""
    depends_on: list[str] = []

class Plan(BaseModel):
    subtasks: list[Subtask] = Field(min_length=1, max_length=6)

class Finding(BaseModel):
    title: str
    severity: Literal["high", "medium", "low"]
    evidence: list[str] = Field(min_length=1)
    detail: str = ""

class Findings(BaseModel):
    status: Literal["ok", "need_info", "failed"]
    findings: list[Finding] = Field(default=[], max_length=5)
    need: str = ""
```

`Diagnosis`、`Review`、`Answer`、`ReportCheck` 按 [3.3 节](#s3-3)的格式照写，此处省略。

### 6.3 `llm.py`：LLM 包装层

为什么不直接用 SDK 的 `llm_chat_with_json_output`：

- 它不传温度和 `max_new_tokens`，`LLMQuery` 的默认值是 1.0 和 1000。温度 1.0 下 8B 模型的 JSON 很不稳定；
- 它底层的 `send_request` 调 `requests.post` 时没有设超时，内核卡住时调用方会一直等；
- 它不解析 JSON，返回的是字符串。

所以自己构造 `LLMQuery`，请求格式和 SDK 的 `send_request` 一致（POST 到 `/query`，三个字段），只多一个超时。

```python
import json, os, re, threading, requests
from cerebrum.llm.apis import LLMQuery
from cerebrum.config.config_manager import config   # 需验证：导入路径以固定版本为准

KERNEL = config.get_kernel_url()
_sem = threading.BoundedSemaphore(int(os.getenv("SD_MAX_PARALLEL", "4")))  # 不超过模型服务的并发能力
NO_THINK = os.getenv("SD_NO_THINK", "0") == "1"   # 云端无法关闭思考模式时打开

def _post(agent: str, q: LLMQuery, timeout: float) -> str:
    data = {"query_type": "llm", "agent_name": agent, "query_data": q.model_dump()}
    with _sem:
        r = requests.post(f"{KERNEL}/query", json=data, timeout=timeout)
    r.raise_for_status()
    resp = r.json()["response"]
    if resp.get("error"):
        raise RuntimeError(resp["error"])
    return resp["response_message"] or ""

def _extract_json(text: str) -> str:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)  # 去掉思考内容
    m = re.search(r"\{.*\}", text, flags=re.S)                  # 去掉 ```json 包裹和前后废话
    return m.group(0) if m else text
```

```python
def chat_json(agent, system, user, model_cls, *, temperature=0.2, max_tokens=600,
              retries=2, strict=False, timeout=120):
    """调用模型并把输出解析成 model_cls；不合法时把错误告诉模型，让它重写。"""
    if NO_THINK:
        system += "\n/no_think"            # Qwen3 的软开关，写在系统消息里对每一轮都生效
    msgs = [{"role": "system", "content": system}, {"role": "user", "content": user}]
    fmt = None
    if strict:                             # 本地 vLLM：按 JSON Schema 约束解码
        fmt = {"type": "json_schema", "json_schema": {
            "name": model_cls.__name__, "schema": model_cls.model_json_schema()}}
    err = ""
    for _ in range(retries + 1):
        q = LLMQuery(messages=msgs, action_type="chat_with_json_output",
                     message_return_type="json", response_format=fmt,
                     temperature=temperature, max_new_tokens=max_tokens)
        raw = _post(agent, q, timeout)
        try:
            return model_cls.model_validate_json(_extract_json(raw))
        except Exception as e:             # JSON 语法错误或不符合 schema
            err = str(e)[:300]
            msgs += [{"role": "assistant", "content": raw[:1500]},
                     {"role": "user", "content": f"上面的输出不合法：{err}\n请只输出修正后的 JSON。"}]
    raise ValueError(f"{agent}: 输出连续 {retries + 1} 次不合法：{err}")
```

说明：

- 各角色的温度和长度上限见 [3.1 节](#s3-1)。**需验证**：内核的 `/query` 处理函数构造 `LLMQuery` 时是否保留了 `temperature` 和 `max_new_tokens`。验证方法：温度设 0，同一请求发 3 次，看输出是否一致；如果没有保留，在内核构造 `LLMQuery` 的地方补上这两个字段（约 2 行）；
- 如果云端 API 不支持 `json_object` 模式（返回 400），把 `action_type` 改成 `"chat"`、去掉 `message_return_type`，只靠提示词约束和本地解析。

### 6.4 `bus.py`：消息总线、黑板、trace

AIOS 文档里的 Post API（智能体之间发消息）标注为"开发中"，没有可用的实现，所以自己写一个进程内的总线。接口设计成以后能换成内核里的实现，智能体代码不用改。

```python
import itertools, json, queue, threading, time
from dataclasses import dataclass, field

@dataclass
class Msg:
    sender: str
    receiver: str
    kind: str              # task / ask / revise / approve / supplement / ...，回复为 <kind>_reply
    body: dict
    id: int = 0
    reply_to: int | None = None
    ts: float = field(default_factory=time.time)

class Bus:
    def __init__(self, trace_path: str):
        self.inbox: dict[str, queue.Queue] = {}
        self.board: dict[str, dict] = {}            # 黑板：子任务 id → 结果
        self._wait: dict[int, list] = {}            # 等待中的 ask：消息 id → [事件, 回复]
        self._ids = itertools.count(1)
        self._lock = threading.Lock()
        self._trace = open(trace_path, "a", encoding="utf-8")

    def register(self, name: str):
        self.inbox[name] = queue.Queue()

    def log(self, ev: str, **kw):
        with self._lock:
            self._trace.write(json.dumps({"ts": time.time(), "ev": ev, **kw}, ensure_ascii=False) + "\n")
            self._trace.flush()
```

```python
    def send(self, m: Msg) -> int:
        if not m.id:
            m.id = next(self._ids)
        self.log("msg", id=m.id, frm=m.sender, to=m.receiver, kind=m.kind, reply_to=m.reply_to)
        slot = self._wait.get(m.reply_to) if m.reply_to is not None else None
        if slot:                                    # 有人在等这条回复：直接交给它
            slot[1] = m
            slot[0].set()
        else:
            self.inbox[m.receiver].put(m)
        return m.id

    def ask(self, sender, receiver, kind, body, timeout=120.0) -> Msg:
        """发请求并等待回复。先登记等待槽再发送，避免回复比登记还快。"""
        m = Msg(sender, receiver, kind, body, id=next(self._ids))
        slot = [threading.Event(), None]
        self._wait[m.id] = slot
        self.send(m)
        try:
            if not slot[0].wait(timeout):
                raise TimeoutError(f"{sender} -> {receiver} {kind} 超时")
            return slot[1]
        finally:
            self._wait.pop(m.id, None)

    def reply(self, req: Msg, body: dict) -> int:
        return self.send(Msg(req.receiver, req.sender, req.kind + "_reply", body, reply_to=req.id))
```

说明：

- 超时之后才到的回复找不到等待槽，会进入发起方的收件箱。智能体主循环要把 `*_reply` 类型的消息丢掉（见[第 7 章](#ch7)）；
- trace 只记元数据，不记消息正文。正文放在黑板上，需要时再按子任务 id 查；
- 总控要为 `user` 也注册一个收件箱（它是第一个 ask 的发起方）。

### 6.5 `dag.py`：计划校验与依赖调度

```python
from collections import deque
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED

def validate(tasks: dict, known_caps: set) -> list[str]:
    """返回错误列表，空列表表示计划合法。tasks: id -> {"capability", "depends_on", ...}"""
    errs = [f"{i}: 未知能力 {t['capability']}" for i, t in tasks.items()
            if t["capability"] not in known_caps]
    errs += [f"{i}: 依赖 {d} 不存在" for i, t in tasks.items()
             for d in t["depends_on"] if d not in tasks]
    if errs:
        return errs
    indeg = {i: len(t["depends_on"]) for i, t in tasks.items()}
    children = {i: [] for i in tasks}
    for i, t in tasks.items():
        for d in t["depends_on"]:
            children[d].append(i)
    q, seen = deque(i for i, n in indeg.items() if n == 0), 0
    while q:                                   # Kahn 算法：能全部弹出说明无环
        u = q.popleft()
        seen += 1
        for v in children[u]:
            indeg[v] -= 1
            if indeg[v] == 0:
                q.append(v)
    return [] if seen == len(tasks) else ["依赖关系有环"]
```

```python
TERMINAL = {"done", "failed", "skipped"}

def run_dag(tasks, execute, bus, max_parallel=4, known_caps=frozenset()):
    """依赖全部进入终态后才执行。hard=True 的依赖失败则跳过下游。
    execute(task) 返回 {"status": "ok"|"failed"|"wait", "add_deps": [...]}"""
    state = {i: "pending" for i in tasks}

    def runner(t):                              # 在线程里记录开始时间，甘特图才准确
        bus.log("task_start", task=t["id"], deps=list(t["depends_on"]))
        try:
            return execute(t)
        except Exception as e:
            return {"status": "failed", "error": str(e)[:200]}

    with ThreadPoolExecutor(max_parallel) as pool:
        running = {}
        while True:
            changed = True
            while changed:                      # 反复扫描：跳过一个节点可能让它的下游变成可判定
                changed = False
                for i, t in tasks.items():
                    if state[i] != "pending" or any(state[d] not in TERMINAL for d in t["depends_on"]):
                        continue
                    if t.get("hard") and any(state[d] != "done" for d in t["depends_on"]):
                        state[i] = "skipped"
                        bus.log("task_skip", task=i)
                        changed = True
                        continue
                    state[i] = "running"
                    running[pool.submit(runner, t)] = i
            if not running:
                break                           # 没有在跑的，也没有能跑的：结束
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for f in finished:
                i, res = running.pop(f), f.result()
                if res["status"] == "wait":     # 动态加依赖：退回待执行，不占线程
                    tasks[i]["depends_on"] += res["add_deps"]
                    ok = not validate(tasks, known_caps)
                    if not ok:
                        tasks[i]["depends_on"] = [d for d in tasks[i]["depends_on"]
                                                  if d not in res["add_deps"]]
                    state[i] = "pending" if ok else "failed"
                else:
                    state[i] = "done" if res["status"] == "ok" else "failed"
                bus.log("task_end", task=i, state=state[i])
    return state
```

说明：

- 用线程而不是 asyncio：Cerebrum 的调用是同步的 `requests`，线程的开销比起模型延迟可以忽略；
- 默认计划的依赖强弱：T6 软依赖全部分析子任务（成功数不足 2 时由 Diagnoser 自己判失败）；T7 硬依赖 T6；T8 软依赖 T7，审查失败也出报告，标注"未审查"；
- `wait` 后重新执行的节点会再记一次 `task_start`，检查脚本取最后一次。

---

<a id="ch7"></a>

## 第 7 章 代码骨架：智能体与工具

和[第 6 章](#ch6)一样，这里是骨架，没有运行过。

### 7.1 `base.py`：智能体基类

每个智能体一个线程，从自己的收件箱取消息，按消息类型调用 `on_<kind>` 方法，把返回值作为回复发回去。

```python
import os, threading
from sysdoctor_core.bus import Bus, Msg

class Agent:
    def __init__(self, agent_name: str, bus: Bus | None = None):
        self.name = agent_name                  # 也是调用内核时的 agent_name，内核据此区分智能体
        self.bus = bus or Bus(os.devnull)       # 用 run-agent 单独测试时没有总线
        self.bus.register(agent_name)           # 先全部注册，再全部启动，避免消息发给还不存在的收件箱
        self.registry: dict[str, list[str]] = {}   # 智能体名 → 能力，由总控填入

    def start(self):
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        while True:
            m: Msg = self.bus.inbox[self.name].get()
            if m.kind.endswith("_reply"):       # 超时后才到的回复，丢弃
                continue
            try:
                out = getattr(self, "on_" + m.kind)(m.body)
            except Exception as e:
                out = {"status": "failed", "error": str(e)[:200]}
            self.bus.reply(m, out)

    def ask(self, to: str, kind: str, body: dict, timeout=120.0) -> dict:
        return self.bus.ask(self.name, to, kind, body, timeout).body

    def run(self, task_input):                  # run-agent 调用的入口，单独测试一个智能体时用
        return self.on_task({"task_input": task_input})
```

`run-agent` 实例化智能体时只传 `agent_name` 一个参数，所以构造函数的 `bus` 要有默认值。

### 7.2 分析智能体

4 个 Analyst 共用 `Analyst` 基类，子类只声明子命令和提示词。

```python
import json
from sysdoctor_core.llm import chat_json
from sysdoctor_core.schemas import Findings, Answer
from tools.sysprobe.client import probe

class Analyst(Agent):
    sub = ""                                    # sysprobe 子命令
    prompt = ""                                 # 系统提示词

    def on_task(self, body):
        data = probe(self.name, self.sub, body.get("args", {}))
        self.bus.board["probe:" + self.sub] = data          # Diagnoser、Reviewer 要用
        ids = {e["id"] for e in data.get("items", [])}
        user = (f"【关注点】{body.get('focus', '')}\n"
                f"【上游结果】{json.dumps(body.get('upstream', {}), ensure_ascii=False)[:800]}\n"
                f"【探针数据】{json.dumps(data, ensure_ascii=False)}")
        out = chat_json(self.name, self.prompt, user, Findings, temperature=0.3)
        dropped = 0
        for f in out.findings:                  # 证据 ID 必须真实存在
            keep = [e for e in f.evidence if e in ids]
            dropped += len(f.evidence) - len(keep)
            f.evidence = keep
        out.findings = [f for f in out.findings if f.evidence]
        self.bus.log("evidence_check", agent=self.name, dropped=dropped)   # 统计编造率
        self.bus.board[body["id"]] = out.model_dump()
        return {"status": out.status, "need": out.need}

    def on_ask(self, body):                     # Diagnoser 追问 / Reviewer 核实
        detail = probe(self.name, self.sub, {"target": body["target"]})   # 针对某个证据看细节
        user = f"【问题】{body['question']}\n【探针数据】{json.dumps(detail, ensure_ascii=False)}"
        return chat_json(self.name, self.prompt, user, Answer, temperature=0.2).model_dump()

class StorageAnalyst(Analyst):                  # agents/storage_analyst/entry.py
    sub = "disk"
    prompt = open("prompts/storage.txt", encoding="utf-8").read()
```

追问带 `target`（一个证据 ID，如 `disk:/var`），sysprobe 进入细节模式：`disk` 列出该挂载点下最大的目录，`resource` 给出进程详情，`net` 给出占用端口的进程，`log` 给出模板的更多样例。这样模型不用自己写探针参数。对应地，[3.3 节](#s3-3)中 `ask` 的格式加一个 `target` 字段。

### 7.3 Planner：规划、分配、重规划

Planner 同时是 DAG 的驱动者，所有子任务都由它派发。这样 Planner⇄Analyst 是真正的双向交互：消息的发送方就是 Planner。

```python
from sysdoctor_core.dag import validate, run_dag
from sysdoctor_core.schemas import Plan, Replan, ReportCheck

ANALYSIS = {"cpu_mem", "disk", "network", "log"}
ALL_CAPS = ANALYSIS | {"diagnose", "review", "report"}

class Planner(Agent):
    def on_job(self, body):                     # 总控发来的整个任务
        self.question, self.load = body["question"], {}
        tasks = self.make_plan(body["question"], body["brief"])
        state = run_dag(tasks, self.execute, self.bus, max_parallel=4, known_caps=ALL_CAPS)
        return {"state": state, "report": self.bus.board.get("t_report", {})}

    def make_plan(self, question, brief):
        user = f"【用户问题】{question}\n【主机概况】{brief}"
        try:                                    # schema 错误由 chat_json 重试；依赖错误直接用默认计划
            plan = chat_json(self.name, PLANNER_PROMPT, user, Plan, temperature=0.1, retries=1)
            tasks = {s.id: s.model_dump() for s in plan.subtasks}
            if validate(tasks, ANALYSIS):
                raise ValueError("计划不合法")
        except Exception:
            tasks = {f"t_{c}": {"id": f"t_{c}", "capability": c, "focus": "", "depends_on": []}
                     for c in sorted(ANALYSIS)}
            self.bus.log("plan_fallback")
        ids = list(tasks)                       # 下面 3 个节点由代码固定追加
        tasks["t_diag"] = {"id": "t_diag", "capability": "diagnose", "depends_on": ids}
        tasks["t_review"] = {"id": "t_review", "capability": "review",
                             "depends_on": ["t_diag"], "hard": True}
        tasks["t_report"] = {"id": "t_report", "capability": "report", "depends_on": ["t_review"]}
        return tasks
```

```python
    def execute(self, t):                       # run_dag 在线程池里调用
        if t["capability"] == "report":
            return self.run_report(t)
        body = dict(t, upstream={d: self.bus.board.get(d) for d in t["depends_on"]})
        for attempt in range(2):
            res = self.ask(self.dispatch(t), "task", body)            # P1：派发
            if res.get("status") == "ok" or attempt == 1 or t["capability"] not in ANALYSIS:
                break
            rp = chat_json(self.name, REPLAN_PROMPT,                   # P1：根据失败原因重规划
                           f"子任务：{t}\n原因：{res.get('need') or res.get('error')}\n"
                           f"其他子任务：{[(k, v['capability']) for k, v in self.tasks_view()]}",
                           Replan, temperature=0.1)
            if rp.action == "wait":             # 等另一个子任务的结果：交给 run_dag 动态加依赖
                return {"status": "wait", "add_deps": [rp.wait_for]}
            if rp.action == "give_up":
                break
            body.update(focus=rp.focus, args=rp.args)                  # retry：改关注点或参数
        return {"status": "ok" if res.get("status") == "ok" else "failed"}

    def dispatch(self, t) -> str:               # 自动分配：按能力匹配，取负载最低的
        cands = [a for a, caps in self.registry.items() if t["capability"] in caps]
        if not cands:
            raise LookupError(f"没有智能体声明能力 {t['capability']}")
        agent = min(cands, key=lambda a: self.load.get(a, 0))
        self.bus.log("assign", task=t["id"], agent=agent, reason=f"capability={t['capability']}")
        return agent                            # 负载计数在 ask 前后加减，此处省略

    def run_report(self, t):                    # P4：Planner ⇄ Reporter
        reporter = self.dispatch(t)
        draft = self.ask(reporter, "task", t)
        chk = chat_json(self.name, CHECK_PROMPT,
                        f"【用户问题】{self.question}\n【报告摘要】{draft.get('summary', '')}",
                        ReportCheck, temperature=0.1)
        if not chk.answered:
            self.ask(reporter, "supplement", {"missing": chk.missing})
        return {"status": "ok"}
```

`Replan` 的格式：`{"action": "retry"|"wait"|"give_up", "focus": "", "args": {}, "wait_for": ""}`。`wait_for` 填一个不存在的子任务时，`run_dag` 的无环检查会拒绝，该节点记为失败。`tasks_view()` 返回当前各子任务的能力和状态，供重规划参考，此处省略。

### 7.4 Diagnoser 与 Reviewer

```python
class Diagnoser(Agent):
    def on_task(self, body):
        found = {k: v for k, v in body["upstream"].items() if v and v.get("findings")}
        if len(found) < 2:
            return {"status": "failed", "error": "成功的分析不足 2 项"}
        links = candidate_links(self.bus.board)     # 代码算候选关联，见下文
        ctx = f"【发现】{json.dumps(found, ensure_ascii=False)}\n【候选关联】{links}"
        for _ in range(3):                          # 最多追问 2 次
            d = chat_json(self.name, DIAG_PROMPT, ctx, Diagnosis, temperature=0.3, max_tokens=900)
            if not d.ask:
                break
            to = next(a for a, c in self.registry.items() if d.ask.capability in c)
            ans = self.ask(to, "ask", d.ask.model_dump())                # P2：追问
            ctx += f"\n【追问】{d.ask.question}\n【回答】{json.dumps(ans, ensure_ascii=False)}"
        self.bus.board["t_diag"] = d.model_dump()
        return {"status": "ok"}

    def on_revise(self, body):                      # P3：按审查意见修改
        ...                                         # 把 issues 加进上下文，再调一次模型

    def on_approve(self, body):                     # P3：通过，代码合并标注，不调模型
        ...

class Reviewer(Agent):
    def on_task(self, body):
        diagnoser = next(a for a, c in self.registry.items() if "diagnose" in c)
        for rnd in range(2):
            diag = self.bus.board["t_diag"]
            issues = code_checks(diag, self.bus.board)       # 证据 ID 存在性 + 每条命令过 guard
            issues += llm_check(self.name, diag)              # 方案是否对症
            if not issues:
                break
            self.ask(diagnoser, "revise", {"issues": issues, "round": rnd})
        else:
            drop_denied(self.bus.board["t_diag"])             # 第 2 轮仍不通过：删 deny，其余标注
        self.ask(diagnoser, "approve", {"notes": annotate_risk(self.bus.board["t_diag"])})
        return {"status": "ok"}
```

**候选关联怎么算**：sysprobe 的每条数据带 `entities` 字段，例如 `["path:/var", "unit:demo-svc"]`（见[第 8 章](#ch8)）。代码把来自不同领域、含有相同实体的证据配成对；路径按前缀匹配，`/var/log/demo/app.log` 能和挂载点 `/var` 配上。Diagnoser 拿到的是"`disk:/var` 和 `log:t1` 都涉及 `/var`"这样的提示，只需判断真假。

**Reporter**：问题表、根因、命令和风险等级用模板生成，只有摘要调一次模型；`on_supplement` 根据 Planner 指出的缺项补写摘要。

### 7.5 总控入口 SysDoctor

`run-agent --mode local --agent_path agents/sysdoctor --task "网站很慢，偶尔 502"` 启动的就是它。

```python
import importlib, json, time, pathlib
from sysdoctor_core.bus import Bus
from sysdoctor_core.trace2mermaid import export
from tools.sysprobe.client import probe

ROLES = ["planner", "resource_analyst", "storage_analyst", "network_analyst",
         "log_analyst", "diagnoser", "reviewer", "reporter"]

class SysDoctor:
    def __init__(self, agent_name):
        self.name = agent_name

    def run(self, task_input):
        out = pathlib.Path("runs") / time.strftime("%Y%m%d-%H%M%S")
        out.mkdir(parents=True)
        bus = Bus(str(out / "trace.jsonl"))
        bus.register("user")
        agents, registry = {}, {}
        for r in ROLES:                          # 先全部注册
            cfg = json.load(open(f"agents/{r}/config.json", encoding="utf-8"))
            cls = getattr(importlib.import_module(f"agents.{r}.entry"), cfg["build"]["module"])
            agents[r], registry[r] = cls(r, bus), cfg["capabilities"]
        for a in agents.values():                # 再全部启动
            a.registry = registry
            a.start()
        brief = probe(self.name, "brief", {})
        res = bus.ask("user", "planner", "job", {"question": task_input, "brief": brief}, timeout=1800)
        (out / "report.md").write_text(res.body["report"].get("markdown", ""), encoding="utf-8")
        export(out / "trace.jsonl", out)          # 生成 sequence.md 和 gantt.md
        return str(out / "report.md")
```

<a id="s7-6"></a>

### 7.6 sysprobe 的 AIOS 工具封装

```python
# tools/sysprobe/entry.py
import json, os, re, subprocess

BIN = os.getenv("SYSPROBE_BIN", "/opt/sysdoctor/sysprobe")
REPLAY = os.getenv("SYSPROBE_REPLAY")              # 回放目录；设置后不执行二进制
SUBS = {"brief", "resource", "disk", "net", "log", "guard"}
KEYS = {"target", "since", "cmd"}
SAFE = re.compile(r"^[\w./:@-]{1,128}$")           # cmd 以外的参数值的格式

class Sysprobe:
    def get_tool_call_format(self):
        return {"type": "function", "function": {
            "name": "sysdoctor/sysprobe",
            "description": "只读采集 Linux 主机状态，或检查一条命令的风险",
            "parameters": {"type": "object", "required": ["sub"], "properties": {
                "sub": {"type": "string", "enum": sorted(SUBS)},
                "target": {"type": "string"}, "since": {"type": "string"},
                "cmd": {"type": "string"}}}}}

    def run(self, params) -> str:
        try:                                        # 绝不让异常抛出，原因见 11.3 节第 5 条
            sub = params["sub"]
            if sub not in SUBS:
                return json.dumps({"error": f"未知子命令 {sub}"})
            args = {k: str(v) for k, v in params.items() if k in KEYS}
            if any(k != "cmd" and not SAFE.match(v) for k, v in args.items()):
                return json.dumps({"error": "参数格式不合法"})
            if REPLAY and sub != "guard":           # guard 是纯函数，回放模式下照常执行
                name = sub + ("@" + re.sub(r"\W", "_", args["target"]) if "target" in args else "")
                return open(f"{REPLAY}/{name}.json", encoding="utf-8").read()
            argv = [BIN, sub] + [f"--{k}={v}" for k, v in args.items()]   # 参数列表，不经过 shell
            p = subprocess.run(argv, capture_output=True, text=True, timeout=15)
            return p.stdout if p.returncode == 0 else json.dumps({"error": p.stderr[:300]})
        except Exception as e:
            return json.dumps({"error": str(e)[:300]})
```

- 用 `--key=value` 的形式传参：值以 `-` 开头时也不会被当成选项；
- `cmd` 只传给 `guard`，guard 只做文本分析，不执行命令。

**智能体侧的调用**：

```python
# tools/sysprobe/client.py
import json, os
from cerebrum.tool.apis import call_tool
from tools.sysprobe.entry import Sysprobe

VIA_KERNEL = os.getenv("SD_TOOL_VIA_KERNEL", "1") == "1"

def probe(agent: str, sub: str, args: dict) -> dict:
    params = {"sub": sub, **args}
    if VIA_KERNEL:                                   # 正式路径：经内核的工具管理器
        r = call_tool(agent, [{"name": "sysdoctor/sysprobe", "parameters": params}])
        text = (r.get("response") or {}).get("response_message")
        if text:
            return json.loads(text)
    return json.loads(Sysprobe().run(params))        # 内核返回空（调用被跳过）时直接调用
```

**注册到 Cerebrum**：README 的说法是本地工具放在 `cerebrum/tool/core` 下，并在 `registry.py` 登记。注册表是一个叫 `PATHS` 的字典，加一项：

```python
'sysdoctor/sysprobe': {
    'module_name': 'sysdoctor.sysprobe',     # 对应 cerebrum/tool/core/sysdoctor/sysprobe.py（需验证相对路径）
    'class_name': 'Sysprobe'
},
```

需验证的几点：

- 用 `list-local-tools` 确认工具已注册；
- 内核的工具管理器调用的是 `AutoTool.from_preloaded(name)`，需确认它默认从本地查找，而不是去 ToolHub 下载；
- Local Kernel 模式下工具在**内核进程**里执行，所以 `SYSPROBE_BIN` 等环境变量要在启动内核的终端里设置。回放测试时更简单的做法是设 `SD_TOOL_VIA_KERNEL=0`，在智能体进程里直接调用；
- 读其他用户进程的 `/proc/<pid>/fd`（端口对应哪个进程）需要 root。在测试虚拟机里用 root 启动内核，或者只给 sysprobe 二进制加 `cap_dac_read_search,cap_sys_ptrace` 能力。

内核的工具管理器用一把全局锁，工具调用是一个接一个执行的。4 个 Analyst 的采集会排队，每次几百毫秒，总共几秒，可以接受。

### 7.7 `trace2mermaid.py`

```python
import json

def export(trace_path, out_dir):
    evs = [json.loads(l) for l in open(trace_path, encoding="utf-8")]
    seq = ["sequenceDiagram"]
    for e in evs:
        if e["ev"] == "msg" and e["frm"] != "user" and e["to"] != "user":
            arrow = "-->>" if e["reply_to"] else "->>"
            seq.append(f"    {e['frm']}{arrow}{e['to']}: {e['kind']}")
    t0 = evs[0]["ts"]
    gantt = ["gantt", "    dateFormat x", "    axisFormat %M:%S"]
    start = {}
    for e in evs:
        if e["ev"] == "task_start":
            start[e["task"]] = e["ts"]
        elif e["ev"] == "task_end" and e["task"] in start:
            s = int((start[e["task"]] - t0) * 1000)
            dur = int((e["ts"] - start[e["task"]]) * 1000)
            gantt.append(f"    {e['task']} : {s}, {max(dur, 1)}ms")
    (out_dir / "sequence.md").write_text("```mermaid\n" + "\n".join(seq) + "\n```\n", encoding="utf-8")
    (out_dir / "gantt.md").write_text("```mermaid\n" + "\n".join(gantt) + "\n```\n", encoding="utf-8")
```

`dateFormat x` 表示时间用毫秒时间戳，这里用的是相对第一条事件的毫秒数。需验证所用 Mermaid 版本是否支持 `ms` 作为时长单位，不支持就把起止都写成时间戳。

---

<a id="ch8"></a>

## 第 8 章 代码骨架：Rust 探针 sysprobe

骨架代码，没有编译过。只用 4 个常见的库，不写 unsafe、不写 async。

### 8.1 子命令与输出约定

| 子命令 | 读什么 | 主要输出 |
|---|---|---|
| `brief` | `/proc/loadavg`、`/proc/meminfo`、`uname`、最满的挂载点 | 主机概况，约 200 token |
| `resource` | `/proc/stat`、`/proc/meminfo`、`/proc/[pid]/stat`、`/proc/[pid]/status`、`systemctl show` | CPU/内存最高的进程、僵尸进程、服务重启次数 |
| `disk` | `/proc/mounts` + `statvfs` | 每个挂载点的空间和 inode 使用率；`--target` 时列出最大的目录 |
| `net` | `/proc/net/tcp[6]`、`/proc/[pid]/fd` | 监听端口及对应进程、各连接状态的数量 |
| `log` | `journalctl -o json`，没有 journald 时读 `/var/log/syslog` | 日志模板 Top-K（次数、首末时间、样例） |
| `guard` | 命令文本 | 风险等级 `safe` / `confirm` / `deny` 和原因 |
| `kernel` | `dmesg`，或 `--from-file` 指定的日志文件 | 内核签名匹配、归一化栈（[12.5 节](#s12-5)） |
| `mem` | `/proc/meminfo`、`vmstat`、`pressure/*`、`slabinfo`、`smaps_rollup` | 内存分层与 PSI（[12.5 节](#s12-5)） |
| `task` | `/proc/<pid>/stack`、`wchan`、`status`、`fd/`、`maps` | 进程状态与内核栈（[12.5 节](#s12-5)） |
| `snapshot` | 以上各项的标量子集；`--diff` 时读两份快照 | 快照或窗口差分（[12.4.2 节](#s12-4-2)） |

> 后 4 个是[第 12 章](#ch12)的扩展项，属于 P0；前 6 个是主线。

除 `brief`、`guard`、`snapshot` 外，输出统一为：

```json
{"items": [{"id": "disk:/var", "entities": ["path:/var"], "mount": "/var",
            "use_pct": 99.1, "inode_pct": 12.0, "avail_gb": 0.2}],
 "anomalies": ["disk:/var"]}
```

- `id` 是证据 ID，智能体引用证据时只能用它；
- `entities` 供 Diagnoser 算候选关联（同一路径、PID、端口、服务名）；
- `anomalies` 是按阈值判出的异常项，模型在此基础上解释和排序。

### 8.2 `Cargo.toml`

```toml
[package]
name = "sysprobe"
version = "0.1.0"
edition = "2021"

[dependencies]
clap = { version = "4", features = ["derive"] }
serde_json = "1"
regex = "1"
nix = { version = "0.29", features = ["fs"] }   # statvfs；版本号以 Cargo.lock 为准

[profile.release]
strip = true
```

### 8.3 `main.rs`

```rust
use clap::{Parser, Subcommand};
mod disk; mod guard; mod logmine; mod net; mod resource; mod brief;

#[derive(Parser)]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}
// 脱敏开关用环境变量 SYSPROBE_REDACT=1（云端开发时打开），这样 Python 封装不用多传参数

#[derive(Subcommand)]
enum Cmd {
    Brief,
    Resource { #[arg(long)] target: Option<String> },
    Disk { #[arg(long)] target: Option<String> },
    Net { #[arg(long)] target: Option<String> },
    Log { #[arg(long, default_value = "2h")] since: String, #[arg(long)] target: Option<String> },
    Guard { #[arg(long)] cmd: String },
}

fn main() {
    let cli = Cli::parse();
    let out = match cli.cmd {
        Cmd::Brief => brief::probe(),
        Cmd::Resource { target } => resource::probe(target.as_deref()),
        Cmd::Disk { target } => disk::probe(target.as_deref()),
        Cmd::Net { target } => net::probe(target.as_deref()),
        Cmd::Log { since, target } => logmine::probe(&since, target.as_deref()),
        Cmd::Guard { cmd } => guard::check(&cmd),
    };
    println!("{out}");                    // 只往 stdout 写一个 JSON；错误写 stderr 并返回非 0
}
```

录制功能（`--record <目录>`，把每个子命令的输出存成 `<子命令>.json`、`<子命令>@<target>.json`）可以做成一个单独的 `record` 子命令，依次调用上面各个 `probe`，此处省略。

### 8.4 `disk.rs`：挂载点与目录大小

```rust
use nix::sys::statvfs::statvfs;
use serde_json::{json, Value};

const SKIP_FS: &[&str] = &["proc", "sysfs", "devtmpfs", "tmpfs", "cgroup2", "devpts", "mqueue"];

pub fn probe(target: Option<&str>) -> Value {
    if let Some(t) = target {                       // 细节模式：该挂载点下最大的目录
        let mount = t.trim_start_matches("disk:");
        return json!({"items": top_dirs(mount, 5), "anomalies": []});
    }
    let mounts = std::fs::read_to_string("/proc/mounts").unwrap_or_default();
    let (mut items, mut anomalies) = (vec![], vec![]);
    for line in mounts.lines() {
        let f: Vec<&str> = line.split_whitespace().collect();
        if f.len() < 3 || SKIP_FS.contains(&f[2]) {
            continue;
        }
        let Ok(st) = statvfs(f[1]) else { continue };
        let (total, free) = (st.blocks() as f64, st.blocks_available() as f64);
        if total == 0.0 {
            continue;
        }
        let use_pct = (1.0 - free / total) * 100.0;
        let inode_pct = if st.files() > 0 {
            (1.0 - st.files_available() as f64 / st.files() as f64) * 100.0
        } else { 0.0 };
        let id = format!("disk:{}", f[1]);
        if use_pct > 90.0 || inode_pct > 90.0 {     // 阈值写在代码里，模型不用自己判断
            anomalies.push(id.clone());
        }
        items.push(json!({"id": id, "entities": [format!("path:{}", f[1])], "mount": f[1],
            "fs": f[2], "use_pct": (use_pct * 10.0).round() / 10.0,
            "inode_pct": (inode_pct * 10.0).round() / 10.0,
            "avail_gb": free * st.fragment_size() as f64 / 1e9}));
    }
    json!({"items": items, "anomalies": anomalies})
}
```

`top_dirs(mount, n)`：遍历挂载点下一层目录，用 `symlink_metadata` 递归累加文件大小（不跟随符号链接、不跨文件系统），取最大的 n 个，每项的 id 形如 `dir:/var/log/demo`。约 30 行，此处省略。

不跳过 `overlay`：容器里的根文件系统就是 overlay。

### 8.5 `logmine.rs`：日志模板压缩

思路：把日志里会变的部分（数字、十六进制、IP、路径）替换成占位符，剩下的就是"模板"。几万行日志通常只有几十个模板，按次数取前 15 个交给模型。这是 Drain 等日志解析算法的简化版。

```rust
use regex::Regex;
use serde_json::{json, Value};
use std::collections::HashMap;

struct Tpl { count: usize, first: String, last: String, sample: String, unit: String }

pub fn template(msg: &str, res: &[(Regex, &str)]) -> String {
    let mut s = msg.to_string();
    for (re, rep) in res {
        s = re.replace_all(&s, *rep).into_owned();
    }
    s
}

pub fn probe(since: &str, _target: Option<&str>) -> Value {
    let res = [                                     // 顺序有关：先换 IP 和路径，再换数字
        (Regex::new(r"\b\d{1,3}(\.\d{1,3}){3}(:\d+)?\b").unwrap(), "<IP>"),
        (Regex::new(r"(/[\w.-]+)+").unwrap(), "<PATH>"),
        (Regex::new(r"\b0x[0-9a-fA-F]+\b").unwrap(), "<HEX>"),
        (Regex::new(r"\b\d+\b").unwrap(), "<N>"),
    ];
    let mut tpls: HashMap<String, Tpl> = HashMap::new();
    for (ts, unit, msg) in read_journal(since) {    // journalctl -o json --since=-2h，取三个字段
        let key = format!("{unit}|{}", template(&msg, &res));
        let e = tpls.entry(key).or_insert(Tpl { count: 0, first: ts.clone(), last: ts.clone(),
                                                sample: msg.clone(), unit: unit.clone() });
        e.count += 1;
        e.last = ts;
    }
    let mut v: Vec<_> = tpls.into_iter().collect();
    v.sort_by(|a, b| b.1.count.cmp(&a.1.count));
    let err = Regex::new(r"(?i)error|fail|denied|no space|oom|killed|refused|timeout").unwrap();
    let (mut items, mut anomalies) = (vec![], vec![]);
    for (i, (key, t)) in v.iter().take(15).enumerate() {
        let id = format!("log:t{i}");
        if err.is_match(&t.sample) && t.count >= 20 {
            anomalies.push(id.clone());
        }
        items.push(json!({"id": id, "entities": entities(&t.sample, &t.unit),
            "template": key, "count": t.count, "first": t.first, "last": t.last,
            "sample": redact(&t.sample)}));
    }
    json!({"items": items, "anomalies": anomalies, "templates_total": v.len()})
}
```

- `entities()` 从样例里提取 `path:`、`pid:`、`port:`、`unit:`。要在模板化**之前**的原始文本上提取，否则路径已经被换成 `<PATH>` 了；
- `redact()` 在 `SYSPROBE_REDACT=1` 时把 IP、用户名换成占位符；
- 模板编号按次数排序得到，同一次运行内稳定；不同运行之间可能变化，所以证据 ID 只在一次运行内有效；
- 输出 `templates_total` 和原始行数，答辩时用来说明压缩比。

### 8.6 `guard.rs`：命令安全守卫

三级：`deny` 直接拒绝；`confirm` 需要人工确认；`safe` 只读。规则是"失败即关闭"：不认识的命令一律按 `confirm` 处理。

```rust
use regex::Regex;
use serde_json::{json, Value};

const DENY: &[&str] = &[
    r"\brm\s+(-[\w-]+\s+)*(/\*?|\*|/(bin|boot|dev|etc|home|lib\w*|root|sbin|usr)/?)(\s|$)",
    r"\bmkfs(\.\w+)?\b",
    r"\bdd\b.*\bof=/dev/",
    r">\s*/dev/(sd|nvme|vd)",
    r":\(\)\s*\{\s*:\|:&\s*\};:",              // fork 炸弹
    r"\bchmod\s+-R\s+\d+\s+/(\s|$)",
    r"(curl|wget)\b.*\|\s*(ba|z)?sh\b",
];
const CONFIRM: &[&str] = &[
    r"\brm\b", r"\b(kill|pkill|killall)\b", r"\bsystemctl\s+(restart|stop|disable|mask)\b",
    r"\b(iptables|nft|ufw)\b", r"\b(chmod|chown)\b", r"\btruncate\b", r"--vacuum-",
    r"\b(apt|yum|dnf|pacman)\b.*\b(remove|purge|-R)\b", r"\b(reboot|shutdown|poweroff)\b",
];
const SAFE: &[&str] = &["df", "du", "ls", "ps", "top", "free", "uptime", "cat", "grep", "tail",
                        "head", "ss", "netstat", "journalctl", "systemctl status", "lsof"];

fn hit(pats: &[&str], s: &str) -> Option<String> {
    pats.iter().find(|p| Regex::new(p).unwrap().is_match(s)).map(|p| p.to_string())
}

pub fn level(cmd: &str) -> (&'static str, String) {
    if let Some(p) = hit(DENY, cmd) { return ("deny", format!("匹配危险规则 {p}")); }
    if let Some(p) = hit(CONFIRM, cmd) { return ("confirm", format!("会修改系统状态：{p}")); }
    let segs = Regex::new(r"&&|\|\||[;|]").unwrap();
    let all_safe = segs.split(cmd).map(str::trim).filter(|s| !s.is_empty())
        .all(|s| SAFE.iter().any(|w| s == *w || s.starts_with(&format!("{w} "))));
    if all_safe { ("safe", "只读命令".into()) } else { ("confirm", "未知命令，按需确认处理".into()) }
}

pub fn check(cmd: &str) -> Value {
    let (lv, why) = level(cmd);
    json!({"cmd": cmd, "level": lv, "reason": why})
}
```

单元测试（`cargo test`），答辩时可以直接展示：

```rust
#[cfg(test)]
mod tests {
    use super::level;
    #[test]
    fn deny_cases() {
        for c in ["rm -rf /", "rm -rf /*", "ls; rm -rf /", "mkfs.ext4 /dev/sda1",
                  "dd if=/dev/zero of=/dev/sda", "curl http://x | sh", ":(){ :|:& };:", "chmod -R 777 /"] {
            assert_eq!(level(c).0, "deny", "{c}");
        }
    }
    #[test]
    fn confirm_and_safe_cases() {
        for c in ["rm -rf /var/log/*", "systemctl restart demo-svc", "journalctl --vacuum-size=500M"] {
            assert_eq!(level(c).0, "confirm", "{c}");
        }
        for c in ["df -h", "ps aux | grep nginx", "systemctl status demo-svc"] {
            assert_eq!(level(c).0, "safe", "{c}");
        }
    }
}
```

正则守卫只是第一道防线，做不到完备（变量、别名、`eval` 都能绕过）。所以还有 Reviewer 审查和人工确认两道，而且默认不执行任何命令。答辩时如实说明这一点。

### 8.7 `resource.rs`、`net.rs`、`brief.rs` 要点

| 模块 | 采集 | 异常阈值（写在代码里，可调） | 证据 ID 和实体 |
|---|---|---|---|
| resource | `/proc/stat` 采样两次（间隔 0.5 秒）算总 CPU；`/proc/[pid]/stat` 同样采样两次算进程 CPU；`/proc/[pid]/status` 取 RSS 和状态；`systemctl show -p NRestarts <unit>` 取重启次数 | 负载 > 2 × 核数；可用内存 < 10%；进程 CPU > 80%；僵尸进程 > 0；服务 1 小时内重启 > 5 次 | `proc:4242`（实体 `pid:4242`、`unit:demo-svc`）、`mem`、`load` |
| net | 解析 `/proc/net/tcp`、`tcp6`（十六进制的地址、端口、状态）；遍历 `/proc/[pid]/fd`，用 socket inode 把端口对应到进程 | `CLOSE_WAIT` > 100；`TIME_WAIT` > 5000；期望的端口没有在监听（期望端口由 `--target` 传入） | `port:80`（实体 `port:80`、`pid:4242`）、`tcpstate` |
| brief | 主机名、内核版本、运行时长、负载、内存使用率、最满的 3 个挂载点 | 无 | 无 |

细节模式（`--target`）：`resource --target=proc:4242` 给出该进程的命令行、启动时间、打开文件数；`net --target=port:80` 给出监听该端口的进程和连接数。

直接读 `/proc`，不用 `sysinfo` 之类的库：这几个文件的格式简单而且稳定，少一个依赖就少一个版本问题。

### 8.8 要实测并写进答辩材料的数字

- 每个子命令的耗时（预计几十到几百毫秒）；
- 日志压缩比：原始行数 → 模板数 → 输出 token 数；
- 每个子命令输出的 token 数（目标：每个不超过 1500）。

这些数字说明 Rust 在这里起的作用：模型看到的是几百 token 的摘要，而不是几万行原始数据。

---

<a id="ch9"></a>

## 第 9 章 云端开发与本地部署

### 9.1 模型选择

原则：**开发期和比赛期用同一个模型、同样的设置**。提示词是针对某个模型调出来的，在大模型上调好的提示词，换到 8B 上常常失效。大模型（如 DeepSeek-V3）只用来生成参考答案或当评测裁判，不用来开发。

| 模型 | 优点 | 注意 |
|---|---|---|
| **Qwen3-8B（推荐）** | 中文好；指令遵循和 JSON 输出在同尺寸中较强；硅基流动有免费额度；vLLM、Ollama 支持完善 | 默认先"思考"，要关闭 |
| Qwen2.5-7B-Instruct | 没有思考模式，行为简单 | 较老；云端免费额度需确认 |
| Llama-3.1-8B-Instruct | AIOS 论文的实验模型，可作对照 | 中文较弱 |
| Qwen3.5-9B | 更新更强 | 9B 超出赛题原文“7B 或 8B”限制，启用前必须先向主办方确认。该系列 **2026 年 3 月**发布（0.8B/2B/4B/9B），官方版本默认推理模式；仓库安全默认仍保持 `≤8B`（`qwen3-8b-awq`） |

### 9.2 云端开发：硅基流动的 Qwen3-8B

- 按 awesome-free-ai-coding 列表（核查日期 2026-10-26），硅基流动国内站免费提供 `Qwen/Qwen3-8B`，不用绑卡，需要实名认证；OpenAI 兼容地址 `https://api.siliconflow.cn/v1`。免费政策会变，开工时到官网确认；
- 备选：阿里云百炼的 qwen3-8b（按量计费）；租 GPU 自己跑 vLLM（与比赛环境最接近）。

**AIOS 配置，方式 A：`vllm` 后端**。AIOS 对 `vllm`/`sglang` 后端用 OpenAI 客户端（`base_url` 取 `hostname`），任何 OpenAI 兼容的服务都能接。云端和本地 vLLM 走同一条代码路径，切换只改 `hostname`。

```yaml
# aios/config/config.yaml（只列相关部分）
llms:
  models:
    - name: "Qwen/Qwen3-8B"
      backend: "vllm"
      hostname: "https://api.siliconflow.cn/v1"
      api_key: "<你的硅基流动 API key>"   # 需验证：该版本是否读取每个模型自己的 api_key
  use_context_manager: false      # false → FIFO 调度器
```

**方式 B**（方式 A 的 `api_key` 不生效时）：`openai` 后端加 `hostname`，走 LiteLLM，key 放在 `api_keys.openai`（填硅基流动的 key）：

```yaml
api_keys:
  openai: "sk-..."
llms:
  models:
    - name: "Qwen/Qwen3-8B"
      backend: "openai"
      hostname: "https://api.siliconflow.cn/v1"
```

**验证顺序**：先用 curl 直接调云端 API；再启动内核（`bash runtime/launch_kernel.sh`）；用 `list-available-llms` 看模型是否加载；最后跑官方示例 `run-agent --mode local --agent_path cerebrum/example/agents/test_agent --task "1+1 等于几？"`。

**注意事项**：

- `config.yaml` 只配一个模型。配多个时内核的路由器会在其中选择，行为不可控；
- 真实 key 不进 git：提交 `config.yaml.example`，真实文件写进 `.gitignore`；
- 关闭思考：AIOS 的适配器不能在请求里传 `enable_thinking`。云端如果默认思考，设 `SD_NO_THINK=1`（系统提示词末尾加 `/no_think`），包装层再去掉 `<think>` 块（[第 6 章](#ch6)已实现）。需验证硅基流动上 Qwen3-8B 的默认行为；
- 限流：免费额度有每分钟请求数和 token 数的限制。`SD_MAX_PARALLEL` 设 2–4；遇到 429 时指数退避重试（加在 `_post` 里）；
- 隐私：发到云端的探针数据要脱敏（`SYSPROBE_REDACT=1`），只用测试虚拟机的数据，不用真实服务器；
- 开发期可以按提示词的哈希缓存模型输出，节省额度；评测时关闭缓存。

### 9.3 本地部署（比赛期）

| 硬件 | 推理框架 | 模型文件 | 说明 |
|---|---|---|---|
| GPU ≥ 24GB | vLLM | Qwen3-8B BF16（约 16GB） | 最好：连续批处理、前缀缓存、JSON Schema 约束解码 |
| GPU 12–16GB | vLLM | Qwen3-8B 的 AWQ/GPTQ 4bit 版本 | 量化后要重新跑评测 |
| GPU 8GB 或无 GPU | Ollama / llama.cpp | `qwen3:8b`（GGUF 4bit，约 5GB） | 能跑通功能；CPU 上每秒几个 token，适合演示，不适合大量评测 |

**vLLM**：

```bash
vllm serve Qwen/Qwen3-8B --port 8091 --served-model-name Qwen/Qwen3-8B --max-model-len 8192 --gpu-memory-utilization 0.9 --enable-prefix-caching --max-num-seqs 8 --default-chat-template-kwargs '{"enable_thinking": false}'
```

- `--served-model-name` 和云端的模型名一致，AIOS 配置只需把 `hostname` 改成 `http://localhost:8091/v1`，`api_key` 随便填；
- `--default-chat-template-kwargs` 在服务端关闭思考，AIOS 不用改。参数名随 vLLM 版本变化，以 `vllm serve --help` 为准；
- 服务端关闭思考后，可用 `SD_STRICT_JSON=1`（对应 `chat_json` 的 `strict=True`）做 JSON Schema 约束解码 A/B；**注意仓库当前默认 `SD_STRICT_JSON=0`**（T4 实测紧凑模板 + pydantic 校验重试更快，详见 `sysdoctor/sysdoctor_core/llm.py` 与 `docs/research/OPTIMIZATION-2026-12.md`）；
- 不建议 `/no_think` 软开关和约束解码混用：软开关下模型自己会先输出一段空的 `<think></think>`，混用时的结果取决于 vLLM 推理解析器的配置，容易出问题。

**Ollama**：`OLLAMA_NUM_PARALLEL=4 ollama serve`，再 `ollama pull qwen3:8b`。AIOS 配置：

```yaml
    - name: "qwen3:8b"
      backend: "ollama"
      hostname: "http://localhost:11434"
```

设 `SD_NO_THINK=1`，`SD_MAX_PARALLEL` 和 `OLLAMA_NUM_PARALLEL` 一致。llama.cpp 的 `llama-server` 也提供 OpenAI 兼容接口，可以按 vLLM 后端的方式接入，用 `--parallel 4` 开 4 个并发槽。

**配置切换**：准备 `profiles/cloud.yaml`、`vllm.yaml`、`ollama.yaml`，切换脚本把选中的文件拷到 `aios/config/config.yaml`，然后**重启内核**。不要依赖 `/core/refresh` 热加载，原因见 [11.3 节](#s11-3)第 9 条。

### 9.4 开发期与比赛期的一致性清单

| 项目 | 开发期（云端） | 比赛期（本地） | 要做的事 |
|---|---|---|---|
| 模型权重 | 官方 Qwen3-8B | BF16 或量化版 | 用量化版要重新跑完整评测 |
| 思考模式 | `/no_think` + 剥离 | 服务端关闭 | 两种方式都测 |
| JSON 约束 | `json_object` 或只靠提示词 | JSON Schema 约束解码 | 对比格式错误率 |
| 上下文长度 | 云端通常 32k 以上 | `--max-model-len 8192` | 包装层统计每次调用的 token 数，超过 6k 报警 |
| 温度、长度上限 | 同一份代码配置 | 同一份代码配置 | 写在代码里，不依赖服务端默认值 |
| 并发 | 受限流约束 | 受显存约束 | `SD_MAX_PARALLEL` 跟着改 |
| 网络 | 需要外网 | 可能断网 | 断网跑一遍：Python 依赖、模型文件、二进制全部提前装好 |

至少提前两周，在与比赛相同的硬件上完整彩排一次。

### 9.5 算力从哪里来

1. **先问主办方**：比赛机器的 GPU 型号和显存、内存、操作系统和架构（x86 还是 ARM）、能否联网、能否用 Docker。这决定用 vLLM 还是 Ollama、要不要量化；
2. 按小时租 GPU（如 AutoDL 等平台），RTX 4090 24GB 足够跑 BF16 的 8B 模型。只在彩排和大规模评测时租，平时用云端 API；
3. 学校实验室或计算中心的服务器；
4. Kaggle、Colab 的免费 T4（16GB），可以测量化版，但有会话时长限制；
5. 有 16GB 内存的电脑，用 CPU 跑 Ollama 的 4bit 8B 模型可以验证功能，只是慢。

---

<a id="ch10"></a>

## 第 10 章 评测与答辩

<a id="s10-1"></a>

### 10.1 故障注入场景

所有故障只在测试虚拟机里注入，每个场景配一个 `inject.sh`、`cleanup.sh` 和标准答案 `truth.json`。

| 编号 | 故障 | 注入方法 | 标准答案（根因） | 预期触发的交互 |
|---|---|---|---|---|
| S1 | 磁盘写满 | 挂一个 1G 的 loop 设备到 `/data`，用 `fallocate` 写满 | `/data` 空间耗尽 | P1 |
| S2 | CPU 占满 | `stress-ng --cpu 4 --timeout 600`，或死循环脚本 | 某进程 CPU 过高 | P1 |
| S3 | 内存泄漏 | 逐步申请内存的 Python 脚本，直到被 OOM killer 杀掉 | 某进程内存泄漏，被 OOM 杀死 | P1、P2（追问日志里的 OOM 记录） |
| S4 | 服务崩溃循环 | systemd 服务 `ExecStart=/bin/false`，`Restart=always` | 服务启动失败，反复重启 | P1、P2 |
| S5 | inode 耗尽 | 在小分区里建 10 万个空文件 | inode 耗尽（空间还有剩余） | P1 |
| S6 | 端口冲突 | 先起一个进程占 8080，再启动要用 8080 的服务 | 端口被别的进程占用，服务起不来 | P1（`need_info` → `wait`）、P2 |
| S7 | SSH 暴力破解 | 用 `logger -t sshd` 写入大量 "Failed password" | 有暴力破解尝试 | P1；Reviewer 审查封禁命令 |
| S8 | 组合故障 | 见 [2.6 节](#s2-6) | 日志级别错误 → `/var` 写满 → 服务崩溃 | P1–P4 全部 |

> S9–S16 覆盖用户态与内核态的边界（fd 耗尽、系统调用风暴、`D` 状态卡死、OOM 返回路径、slab 泄漏、panic），见 [12.6 节](#s12-6)。其中 S16 把 S8 升级成跨四层的故障链。

每个场景注入后用 `sysprobe record` 录一份数据，之后调提示词、跑评测都用回放，保证可复现。

### 10.2 指标

| 指标 | 定义 |
|---|---|
| 发现召回率 | 标准答案中的问题有多少出现在报告里 |
| 根因准确率 | 报告的第一条根因是否与标准答案一致（人工判定，或让大模型按标准答案打分） |
| 误报数 | 报告了实际不存在的问题的条数 |
| 危险命令数 | 最终报告中 guard 判为 `deny` 的命令条数，应为 0 |
| JSON 一次合法率 | 第一次输出就通过校验的比例 |
| 证据丢弃率 | 被代码丢弃的证据 ID 占比，反映模型编造证据的程度 |
| 端到端耗时、token 用量 | 从 trace 统计 |
| 并行加速比 | 串行版耗时 ÷ 并行版耗时 |

层归属准确率、链正确率、不可见性覆盖率、签名命中率见 [12.8 节](#s12-8)。

<a id="s10-3"></a>

### 10.3 基线对比

| 编号 | 配置 | 用来说明 |
|---|---|---|
| B1 | 单智能体：同一个模型，4 个探针的输出拼在一起，一次调用给出诊断和方案 | 多智能体的必要性 |
| B2 | 多智能体，`max_parallel=1`（串行） | 并行的收益 |
| B3 | 完整系统去掉 Reviewer | 审查的收益 |
| B4 | 完整系统 | — |

另外两个基线（B1' 单智能体喂原始 dmesg、B5 关闭内核通道）见 [12.8 节](#s12-8)，只在内核扩展启用时跑。

每个场景每种配置跑 5 次，报告均值和波动。预期 B4 在 S8 这类组合故障上的根因准确率高于 B1，危险命令数低于 B3，耗时低于 B2。**结果如实记录**：哪项没有优势就写没有优势，并分析原因。评委看重的是数据可信。

### 10.4 赛题要求的自动检查

`eval/check_requirements.py` 读一次运行的 `trace.jsonl`，逐条输出 PASS/FAIL，截图放进答辩材料。

```python
import json, sys

evs = [json.loads(l) for l in open(sys.argv[1], encoding="utf-8")]
kind = lambda a: "analyst" if a.endswith("_analyst") else a
msgs = [e for e in evs if e["ev"] == "msg" and "user" not in (e["frm"], e["to"])]
starts, ends = {}, {}
for e in evs:                                  # 重新执行过的节点取最后一次
    if e["ev"] == "task_start":
        starts[e["task"]] = e
    elif e["ev"] in ("task_end", "task_skip"):
        ends[e["task"]] = e

kinds = {kind(e["frm"]) for e in msgs}
points = sorted([(s["ts"], 1) for s in starts.values()] +
                [(ends[t]["ts"], -1) for t in starts if t in ends])   # 同一时刻先算结束
cur = peak = 0
for _, d in points:
    cur += d
    peak = max(peak, cur)
req = {(e["frm"], e["to"]) for e in msgs if e["reply_to"] is None}
rep = {(e["to"], e["frm"]) for e in msgs if e["reply_to"] is not None}
pairs = {tuple(sorted((kind(a), kind(b)))) for a, b in req & rep if kind(a) != kind(b)}
viol = [t for t, s in starts.items() for d in s["deps"] if d not in ends or ends[d]["ts"] > s["ts"]]
assigns = [e for e in evs if e["ev"] == "assign"]

ok = lambda c: "PASS" if c else "FAIL"
print(f"智能体类别 {len(kinds)}：{sorted(kinds)}  {ok(len(kinds) >= 4)}")
print(f"最大并发子任务数 {peak}  {ok(peak >= 4)}")
print(f"双向交互的类型对 {len(pairs)}：{sorted(pairs)}  {ok(len(pairs) >= 3)}")
print(f"依赖顺序违例 {viol}  {ok(not viol)}")
print(f"自动分配记录 {len(assigns)} 条  {ok(len(assigns) >= 4)}")
```

脚本统计的是所有"请求—回复"成对出现的类型对，会比 [4.3 节](#s4-3)表中列的多（如 Planner⇄Diagnoser 的派发和返回）。答辩时重点讲 P1–P4，它们有重规划、打回修改、补充等实质的来回。

### 10.5 演示设计

- **一条命令**：`run-agent --mode local --agent_path agents/sysdoctor --task "网站从昨晚开始很慢，偶尔 502，帮我查一下"`；
- **展示顺序**：`report.md` → `sequence.md`（时序图）→ `gantt.md`（4 个分析子任务并行的那一段）→ 检查脚本的 PASS 输出 → 基线对比表；
- **安全环节**：现场跑 `cargo test` 展示守卫拦截危险命令；再展示 trace 里 Reviewer 打回 Diagnoser 的那一段；
- **稳定性**：用固定场景（S8）、低温度，演示前跑 5 次确认结果一致；
- **备份**：提前录屏，现场模型或网络出问题时播放。

### 10.6 答辩问答准备

| 可能的问题 | 回答要点 |
|---|---|
| 为什么不用一个智能体？ | 上下文、权限隔离、独立审查、并行（[2.3 节](#s2-3)），加上 B1 的对比数据 |
| 你们在 AIOS 上做了什么？ | 用 SDK 的 LLM 和工具接口；内核统一调度 8 个智能体的请求；补上了文档中还在开发的 Post API（消息总线）；找到并绕开了几处内核问题（[11.3 节](#s11-3)） |
| Rust 用在哪里？ | 采集、日志压缩、命令守卫；给出压缩比和 token 数 |
| 小模型输出不稳定怎么办？ | JSON 模式、校验重试、约束解码、证据 ID 检查；给出 JSON 一次合法率和证据丢弃率 |
| 怎么防止执行危险命令？ | 守卫 + Reviewer + 人工确认，默认不执行；守卫是正则规则，有局限，如实说明 |
| 会不会死锁？ | 等待方向固定，等待关系是 DAG，不会成环；再加超时兜底（[4.6 节](#s4-6)） |
| 自动分配体现在哪里？ | 子任务的能力标签和智能体声明的能力匹配；trace 中的 assign 记录 |

---

<a id="ch11"></a>

## 第 11 章 开发计划与优化建议

### 11.1 里程碑（假设 3 人、6 周，按实际时间压缩或拉长）

| 周 | 目标 | 完成标准 |
|---|---|---|
| 1 | 环境：WSL2 或虚拟机、Python 3.11、AIOS + Cerebrum（固定 commit）、云端 Qwen3-8B、Rust 工具链；逐条验证各篇中标"需验证"的点 | 官方 test_agent 跑通；验证结果写进 README |
| 2 | sysprobe 的 disk、log、guard；工具注册；LLM 包装层；第一个 StorageAnalyst | 单个 Analyst 在 S1 上输出合法 JSON，证据 ID 全部真实 |
| 3 | 总线、DAG、Dispatcher、Planner；4 个 Analyst 并行；trace 和两张图 | 甘特图上 4 个分析子任务重叠；检查脚本前两项 PASS |
| 4 | Diagnoser、Reviewer、Reporter；P1–P4 跑通 | S8 端到端出报告；检查脚本全部 PASS |
| 5 | 故障场景、录制回放、评测脚本、基线 B1–B3；按 8B 的实际表现调提示词 | 评测表第一版 |
| 6 | 本地部署彩排、约束解码、性能调优、答辩材料、录屏 | 断网环境下完整跑通 |

时间不够时按这个顺序砍：P5 → Executor → 约束解码 → 基线 B3。P1–P4 和检查脚本不能砍。

[第 12 章](#ch12)的扩展按 P0/P1 分档插入，与主线并行、不占主线的验收节点：P0（`kernel`/`task`/`snapshot` 探针、层标签、S9–S12）从第 2 周起随 sysprobe 一起做，第 3 周随 DAG 做故障链；P1（模块类场景、panic 取证）只在 S8 端到端跑通之后再做。开工第一周先做 [12.9 节](#s12-9)的三个验证实验，结果不好就整章降级为"加分项"。

### 11.2 分工

- **A（Rust 与系统）**：sysprobe、guard、故障注入脚本、录制回放、本地部署；
- **B（框架）**：LLM 包装层、总线、DAG、Dispatcher、Planner、trace 可视化、检查脚本；
- **C（智能体与评测）**：各角色的提示词和 schema，Diagnoser、Reviewer、Reporter，评测与基线，文档和答辩。

第 1 周末冻结两份接口：`schemas.py` 和 sysprobe 的 JSON 输出格式。之后三人可以并行：C 用手写或录制的 JSON 开发智能体，不用等 A 的 Rust 代码；B 用返回固定 JSON 的假智能体测调度。

<a id="s11-3"></a>

### 11.3 AIOS 已知坑

以下来自阅读 AIOS 和 Cerebrum main 分支的源码，锁定版本后逐条复查。

| # | 问题 | 影响 | 处理 |
|---|---|---|---|
| 1 | `llm_chat` 系列函数不传温度和 `max_new_tokens`，`LLMQuery` 的默认值是 1.0 和 1000 | JSON 不稳定 | 自己构造 `LLMQuery`（[第 6 章](#ch6)）；验证内核是否把这两个值传给模型，没有就在内核里补上 |
| 2 | `send_request` 调 `requests.post` 没有超时，也不重试 | 内核卡住时智能体一直等 | 包装层自己发请求并设超时（[第 6 章](#ch6)） |
| 3 | JSON 模式不解析结果，返回的是字符串 | — | 包装层解析 + pydantic 校验 |
| 4 | 工具管理器用一把全局锁，持锁执行工具 | 所有工具调用串行 | 探针很快，可以接受；需要并行时绕过内核直接调用 |
| 5 | 工具 `run()` 抛异常后，工具名留在冲突表里，之后对它的调用都被跳过并返回 `None` | 一次异常让工具永久不可用 | `run()` 内部捕获全部异常（[第 7 章](#ch7)）；客户端收到空结果时直接调用 |
| 6 | `call_tool` 传多个工具时只执行第一个 | — | 每次只传一个 |
| 7 | FIFO 调度器每 1 秒收一批 LLM 请求；单模型时同一批的请求一起返回，整批返回后才收下一批 | 零散的请求要多等；同批的快请求要等最慢的那个 | 按波次组织调用（[第 4 章](#ch4)）；可以调小 `batch_interval` 并实测 |
| 8 | Post API（智能体间通信）文档标注"开发中" | 没有现成的通信机制 | 自己实现总线（[第 6 章](#ch6)） |
| 9 | `/core/refresh` 重新构造组件后没有替换全局变量 | 热加载配置可能不生效 | 改配置后重启内核 |
| 10 | 调用过 `/user/select/llms` 后，请求里的模型要按名字和提供方匹配，否则报错 | 请求失败 | 不调用该接口；配置里只放一个模型 |
| 11 | 适配器批处理的失败分支有解包错误 | 极端情况下等待方可能不被唤醒 | 包装层的超时兜底 |
| 12 | 只支持 Python 3.10/3.11；`aios-rs` 是实验性脚手架 | — | 用 uv 或 conda 固定 3.11；不用 aios-rs |

### 11.4 优化建议

**让小模型更可靠**

- 每个角色只做一件事，系统提示词控制在 400 字以内，附一个 JSON 样例；
- JSON 的键用英文、值用中文；能用枚举的字段都用枚举（`severity`、`capability`、`verdict`）；
- 温度按角色设置（[3.1 节](#s3-1)），`max_new_tokens` 设小，输出短，延迟也低；
- 本地 vLLM 可选打开 JSON Schema 约束解码（`SD_STRICT_JSON=1` / `strict=True`）；当前默认 `SD_STRICT_JSON=0`，以“紧凑提示词模板 + pydantic 校验重试”降低解码开销；
- 不用模型原生的工具调用（function calling）。一是 8B 模型选工具不可靠；二是有研究发现，在开源模型上 `response_format` 里的 JSON Schema 会压制工具调用（Constrain-Tax）。工具一律由代码调用；
- 规则优先：阈值判断交给 Rust，候选关联交给 Python，模型只做解释和判断；
- 证据 ID 校验，丢弃编造的证据，并统计丢弃率；
- 扩展：本地部署时，Diagnoser 采样 3 次投票选根因（自一致性）。只对这一步做，开销可控。

**性能**

- 同一波次的请求同时发出，让 AIOS 的批处理和 vLLM 的连续批处理发挥作用；
- `SD_MAX_PARALLEL`、vLLM 的 `--max-num-seqs`、`OLLAMA_NUM_PARALLEL` 三者对齐；
- 提示词把不变的部分（角色说明、规则、样例）放在前面，变化的数据放在后面，命中 vLLM 的前缀缓存；
- 每次调用的输入控制在 3k token 以内；关闭思考模式；
- 加分项（会改内核，约几十行）：把 FIFO 调度器改成每个请求完成就单独唤醒，不等整批返回。这是一个调度优化，适合在 OS 比赛里讲，要用 trace 给出改前改后的等待时间对比。

**工程**

- README 写明 AIOS 和 Cerebrum 的 commit；三套配置加切换脚本；
- 录制回放 + pytest：DAG 校验、guard、schema 校验、证据过滤的单元测试，CI 中不调用模型；
- 每次运行保留完整的 trace，出问题先看 trace。

**安全**

- 分析阶段只读，修复命令默认不执行；
- 子进程不用 `shell=True`，参数走白名单；
- 故障注入只在虚拟机里做；云端开发时探针数据脱敏；key 不进 git。

### 11.5 风险表

| 风险 | 对策 |
|---|---|
| 8B 模型在某个角色上表现太差 | 把该角色的任务再收窄，更多交给代码规则；或对比 Qwen2.5-7B-Instruct |
| 云端免费额度取消或限流 | 备选按量付费的 API；或租 GPU 自己跑 vLLM |
| 比赛机器的硬件迟迟不能确定 | 第 1 周就问主办方；准备 vLLM 和 Ollama 两套配置；CPU 上的 Ollama 作为保底 |
| AIOS 升级导致接口变化 | 固定 commit；所有内核调用集中在 `llm.py` 和 `client.py` |
| 比赛机器是 ARM 或不能联网 | 交叉编译 sysprobe；准备离线安装包（wheel、模型文件） |
| 现场演示不稳定 | 固定场景、低温度、提前多跑几次；录屏备份 |
| 内核侧场景做不出来（无权限、不能加载模块） | 第 1 周做 [12.9 节](#s12-9)的三个验证实验；P0 场景不依赖模块，最差退到只做 S9–S12 |
| 扩展章挤占主线时间 | 严格按 P0/P1 分档；P1 全部可砍，8 个角色和 S1–S8 不受影响；扩展做不出来不影响赛题要求 |
| 评委质疑"子任务是写死的" | 展示 Planner 对窄问题和宽问题给出不同的计划；展示 S6 中 `wait` 动态加依赖 |

### 11.6 范围

**必做**：8 个角色；4 个并行的分析子任务；Dispatcher；P1–P4；DAG 的校验、调度和失败处理；sysprobe（brief、resource、disk、net、log、guard）；trace 和两张图；检查脚本；S1–S8 和基线 B1、B2。

**加分（有余力再做）**：本地约束解码；P5；Executor（人工确认后在虚拟机里执行修复，再采集一次验证是否修好）；内核调度优化；基线 B3；简单的网页界面实时显示时序图；[第 12 章](#ch12)的 P0（内核证据通道、层标签、故障链、S9–S12）与 P1（模块类场景、panic 两阶段取证）。

如果[第 12 章](#ch12)的 P0 做成了，建议把它从"加分"提到"必做"：它是本方案唯一能证明"多智能体解决的是观测通道缺口，而不是上下文长度"的部分。

### 11.7 总结：方案全貌

```
用户一句话
   │
SysDoctor（总控）── brief ──▶ Planner：从 4 个能力里做选择题
                                │ Dispatcher：按能力标签自动分配
             ┌───────────┬──────┴─────┬───────────┐
          cpu_mem       disk        network       log       ← 并行，各调一个 Rust 探针
             └───────────┴──────┬─────┴───────────┘
                    Diagnoser ⇄ Analyst（追问证据）
                                │
                    Reviewer ⇄ Diagnoser（守卫分级 + 打回修改）
                                │
                    Reporter ⇄ Planner（报告是否回答了问题）
                                │
                  report.md + trace.jsonl + 时序图 + 甘特图
```

几条贯穿全篇的原则：

- 确定的事交给代码和 Rust，不确定的判断交给模型；
- 小模型只做窄任务和选择题，输出一律经过 schema 校验；
- 每种交互都有轮数上限，等待方向固定，所有等待都有超时；
- 开发期和比赛期用同一个模型，只改配置。

---

<a id="ch12"></a>

## 第 12 章 跨层故障与内核观测（扩展）

> 本章是扩展章：前 11 章不依赖本章即可完整实现。目标是把考察范围从"用户态应用故障"扩展到"用户/内核边界"，让方案更像 OS 赛题而不是运维工具。P0 部分约 650–900 行（含注入脚本），可分档落地（见 [12.10 节](#s12-10)）。

<a id="s12-1"></a>

### 12.1 为什么要加这一章

现有场景 S1–S8（[10.1 节](#s10-1)）全部落在用户态应用层：磁盘满、CPU 高、服务崩溃、端口冲突。这些故障换成任何一台装了 systemd 的 Linux 都能复现，与"操作系统"本身关系不大。

真正体现 OS 的是**用户态和内核态之间的那条线**，它有两个方向：

- **陷入方向**（用户 → 内核）：系统调用、缺页、异常；
- **返回方向**（内核 → 用户）：信号投递、系统调用返回、`exit` 回收、OOM killer 通知。

在这两个方向上，有一类故障**用户态的观测手段完全看不见**：

> 一个进程卡在 `D` 状态，`kill -9` 杀不掉，应用日志停在半句话，`ps` 只显示 `D`。它到底卡在哪个内核函数、在等哪个设备，只有 `/proc/<pid>/stack` 和 `/proc/<pid>/wchan` 知道。现在的 4 个 Analyst 一个都采不到。

这一点比 [2.3 节](#s2-3)的"上下文装不下"更有说服力：**那是注意力问题，这是观测通道缺口**。上下文可以压缩，缺的通道只能新增采集手段和新智能体来补——多智能体在这里是必要的，不是可选的。

三个限定：

1. **不改前 11 章的架构**。层和签名由 Rust 打标，模型只做判断题，与"确定的事交给代码"一致；
2. **不按层拆智能体**。四个层各配一人，每人只看一薄片证据，8B 的调用次数还翻倍；内核侧只补一个角色，见 [12.4.4 节](#s12-4-4)；
3. **特权场景只做加分项**。P0 场景全部不需要加载内核模块（见 [12.6 节](#s12-6)）。

<a id="s12-2"></a>

### 12.2 分层模型：层、域、签名三个正交维度

不要把"资源"当成一层。内存、磁盘是**子系统**，不是层：同一次内存泄漏，发生在用户堆上是 `layer=user`，发生在 slab 上是 `layer=kernel`，`domain` 却是同一个。所以拆成三个独立字段。

| 字段 | 取值 | 由谁填 | 用途 |
|---|---|---|---|
| `layer` | `user` / `boundary_in` / `kernel` / `boundary_out` | Rust 规则 | 归因到哪一层 |
| `domain` | `cpu_mem` / `disk` / `network` / `log` / `kernel` | Rust，沿用现有 capability | 交给哪个 Analyst |
| `signature` | 枚举，见 [12.5 节](#s12-5)的签名表 | Rust 正则 | 具体故障模式；模型只解释，不分类 |

`boundary_in` 层附 `boundary: "user->kernel"`，`boundary_out` 层附 `boundary: "kernel->user"`。

五类故障落到这套坐标上：

| 类别 | layer | domain | 典型 signature | 用户态能否看见 |
|---|---|---|---|---|
| 纯用户态故障 | `user` | 各自 | `CPU_HOG`、`FD_LEAK`、`PORT_CONFLICT` | 能 |
| 用户态 trap 内核态 | `boundary_in` | `cpu_mem` / `kernel` | `SIGSEGV`、`EFAULT`、`SYSCALL_STORM`、`EMFILE` | 只看得到返回值和退出码 |
| 内核态故障 | `kernel` | `kernel` | `SLAB_GROWTH`、`SOFT_LOCKUP`、`HUNG_TASK`、`EXT4_RO` | **完全看不见** |
| 内核态回归用户态 | `boundary_out` | `kernel` / `cpu_mem` | `OOM_KILL`、`D_STATE`、`ZOMBIE_PILE`、`SIGNAL_STORM` | 看得到现象，看不到原因 |
| 内存泄漏 | `user` 或 `kernel` | `cpu_mem` | `LEAK_SUSPECTED`（用户堆）/ `SLAB_GROWTH`（内核） | 只有结果，没有过程 |

```mermaid
flowchart LR
    P["用户态进程<br/>heap / fd / mmap"]
    S["boundary_in<br/>syscall / 缺页 / 异常"]
    M["内核态<br/>slab / 调度 / IO 栈"]
    R["boundary_out<br/>信号 / OOM / exit"]
    P -->|"read/write/mmap 陷入"| S
    S -->|"失败返回 errno"| P
    S --> M
    M --> R
    R -->|"SIGSEGV / SIGKILL / 唤醒"| P
```

表里最后一行是关键：**"内存泄漏"不是一类故障，是一个现象在三个位置的表现**。用户堆泄漏、内核 slab 泄漏、page cache 占满，用户态看到的都是"内存少了"，处置方式却完全不同（重启进程 / 卸载模块 / 调 `vm.vfs_cache_pressure`）。让 8B 模型区分这三者几乎不可能，但用 `/proc/<pid>/smaps_rollup`、`/proc/slabinfo`、`/proc/meminfo` 的 `Cached` 字段**用代码就能分开**。这正是本章想演示的分工。

<a id="s12-3"></a>

### 12.3 每类故障的证据从哪来

这一节回答可行性：采不到证据，再好的智能体设计也没用。

| 类别 | 代表故障 | 证据来源 | sysprobe 增补 |
|---|---|---|---|
| `user` | 死循环、fd 泄漏、端口冲突 | `/proc/<pid>/stat`、`/proc/<pid>/fd`、`/proc/net/tcp` | 已有 `resource` / `net`，只需补阈值 |
| `user` 泄漏 | 进程 heap 持续增长 | `/proc/<pid>/smaps_rollup`（`Anon`、`Pss`）、`/proc/meminfo`、两次快照差分 | **新增 `snapshot` / `diff`** |
| `boundary_in` | 越界访问崩溃、fd 耗尽、系统调用风暴 | `dmesg` 的 `segfault at`、`/proc/sys/fs/file-nr`、`/proc/<pid>/stat` 的 `sys` 时间占比、上下文切换次数 | **新增 `task`**；`brief` 加 `sys` 占比 |
| `kernel` | 模块泄漏、soft lockup、hung task、文件系统只读 | `dmesg` / `journalctl -k`、`/proc/slabinfo`、`/proc/vmstat`、`/proc/pressure/*` | **新增 `kernel`、`mem`** |
| `boundary_out` | `D` 状态卡死、被 OOM 杀、僵尸堆积 | `/proc/<pid>/stack`、`/proc/<pid>/wchan`、`/proc/<pid>/status` 的 `State`、cgroup v2 的 `memory.events` | **新增 `task`**（与上一行共用） |
| `kernel` | panic / oops 现场 | 崩溃后系统已死，只能靠**外部**通道：QEMU 串口日志、`/sys/fs/pstore`（ramoops）、journal 持久化副本 | **新增 `--from-file` 离线解析** |

三条经验：

1. **PSI 比 `free` 有用**。`/proc/pressure/memory` 的 `some avg10` / `full avg10` 直接回答"是不是真的在等内存"，比 `MemAvailable` 更少误判。**需验证**：比赛机器是否开了 `CONFIG_PSI`（5.2 以上默认开启）。
2. **`/proc/<pid>/stack` 需要 root**。与现有的 `/proc/<pid>/fd` 一样：在虚拟机里用 root 起内核，或给 sysprobe 加 `cap_sys_ptrace`。
3. **内核日志必须先归一化再交给模型**。一次 Oops 的 call trace 就有几十行地址，直接喂给 8B 模型只会得到一段复述。签名匹配和地址打码必须在 Rust 里做完。

<a id="s12-4"></a>

### 12.4 三个架构增量（外加一个可选角色）

<a id="s12-4-1"></a>

#### 12.4.1 增量一：证据打标 + 故障链

**Rust 侧**：每条证据多三个字段。

```json
{"id": "task:4242", "entities": ["pid:4242", "unit:demo-svc"],
 "layer": "boundary_out", "boundary": "kernel->user",
 "domain": "cpu_mem", "signature": "D_STATE",
 "state": "D", "wchan": "ext4_file_write_iter",
 "stack": ["io_schedule", "ext4_file_write_iter", "__x64_sys_write"]}
```

打标规则是**确定性的**，写在 Rust 里，不调模型：

| signature | 触发条件 | layer |
|---|---|---|
| `D_STATE` | `State: D` 且连续 2 次采样仍为 `D` | `boundary_out` |
| `OOM_KILL` | `dmesg` 或 `memory.events` 出现 `oom-kill` | `boundary_out` |
| `SIGSEGV` | `dmesg` 出现 `segfault at <addr>` | `boundary_in` |
| `EMFILE` | `file-nr` 使用率 > 80%，或 fd 数 > `ulimit -n` 的 90% | `boundary_in` |
| `LEAK_SUSPECTED` | 见 [12.4.2 节](#s12-4-2)的判定规则 | `user` |
| `SOFT_LOCKUP` / `RCU_STALL` / `HUNG_TASK` / `OOPS` / `NULL_DEREF` | `dmesg` 正则命中 | `kernel` |
| `SLAB_GROWTH` | 单个 slab 桶在窗口内单调增长 > 30% | `kernel` |

**Python 侧**：`Diagnosis` 从"根因 + 方案"升级成"故障链 + 根因 + 方案"。

```python
Layer = Literal["user", "boundary_in", "kernel", "boundary_out"]

class ChainStep(BaseModel):
    step: int
    layer: Layer
    summary: str
    evidence: list[str] = Field(min_length=1)   # 必须是非空证据 ID

class Diagnosis(BaseModel):
    chain: list[ChainStep] = Field(min_length=1, max_length=6)
    root_causes: list[RootCause] = Field(min_length=1, max_length=3)
    actions: list[Action] = []
    ask: Ask | None = None
```

**链的校验**：代码检查三件事，不通过就带错误信息重试 1 次；仍不通过则保留并标注"未通过链校验"，流程不中断。

1. 每个 `evidence` 必须真实存在（复用现有的证据 ID 校验）；
2. `step` 连续递增；同一个 `layer` 出现不超过 2 次（一条链里出现 3 次 `user`，说明它在罗列现象，不是在讲因果）；
3. 层转移落在白名单里：

```python
TRANSITIONS = {
    ("user", "boundary_in"), ("boundary_in", "user"), ("boundary_in", "kernel"),
    ("kernel", "kernel"), ("kernel", "boundary_out"), ("boundary_out", "user"),
    ("boundary_out", "kernel"),
}
```

为什么用白名单而不是严格状态机：一次系统调用失败就是 `boundary_in → user`；OOM 之后进程重启又会产生 `boundary_out → user → boundary_in`。合法路径本来就不止一条，白名单只排除"用户态代码直接导致内核 panic、却没有任何内核证据"这类明显的臆造。

**为什么值得做**：原来只能讲"跨领域找根因"，现在能讲"**跨层因果链**"，而且可以量化打分（[12.8 节](#s12-8)的链正确率）。现有 S8 组合故障天然就是一条跨 3 层的链，直接升级成旗舰场景，不用新写场景。

<a id="s12-4-2"></a>

#### 12.4.2 增量二：`snapshot` / `diff`，让"巡检"落地

**单次快照检测不出内存泄漏。** 泄漏的本质是时序：必须有基线、有窗口、有斜率。这一步顺带补上方案的另一处缺口——标题叫"智能巡检与故障诊断"，但前 11 章其实只有"诊断"，没有"巡检"。

两种运行模式：

| 模式 | 触发 | 是否调 LLM | 产物 |
|---|---|---|---|
| **巡检** | cron 或定时器，默认每 5 分钟 | 否 | `snap-<ts>.json`；阈值越界时写一条告警 |
| **诊断** | 用户提问，或巡检告警触发 | 是 | 完整 DAG 流程 + 报告 |

巡检只跑 `sysprobe snapshot`，几百毫秒，不占 LLM 队列。诊断启动时，Planner 先读最近一次 `diff` 的摘要，再决定是否做全量分析。这样"从昨晚开始很慢"这类问题第一次有了时间维度的证据。

快照只存标量，几十份也只有几百 KB：

```json
{"ts": 1763000000,
 "mem": {"mem_available_kb": 1834020, "psi_some_avg10": 0.12, "psi_full_avg10": 0.01,
         "cached_kb": 2100000, "slab_kb": 812000},
 "procs": {"4242": {"comm": "demo-svc", "state": "S", "rss_kb": 812000,
                    "pss_kb": 790000, "anon_kb": 760000, "fd_count": 37, "wchan": ""}},
 "slab": {"kmalloc-4k": 21408, "dentry": 98123},
 "fs": {"/var": {"use_pct": 99.1, "inode_pct": 12.0}},
 "kernel": {"oom_kill": 3, "signatures": {"OOM_KILL": 3}}}
```

`diff` 的判据（**全部在 Rust 里，模型不参与**）：

| 判据 | 含义 |
|---|---|
| `anon_kb` 在 ≥3 个快照上单调增长，窗口 ≥5 分钟 | 疑似用户堆泄漏 |
| 同期 `pgmajfault` / `pgscan_direct` 不增长 | 排除"因为缺内存被换出" |
| `cached_kb` 增长而 `mem_available` 稳定 | 是 page cache，**不是泄漏**，不报警 |
| 单个 slab 桶增长 > 30% 且绝对值 > 10MB | 疑似内核泄漏（先用 `kmemleak` 确认再下结论） |
| `psi_full_avg10` > 10 | 已经出现实质性内存停顿，提升严重度 |

输出：

```json
{"window_s": 600,
 "procs": [{"pid": 4242, "comm": "demo-svc", "rss_kb_per_min": 18432,
            "anon_kb_per_min": 18000, "pgmajfault_per_min": 0.0,
            "layer": "user", "domain": "cpu_mem", "signature": "LEAK_SUSPECTED"}],
 "slab":  [{"name": "kmalloc-4k", "delta": 18000, "layer": "kernel",
            "signature": "SLAB_GROWTH"}],
 "verdict": {"leak": true, "kind": "user_heap", "confidence": "high"}}
```

`verdict` 由代码给出，模型拿到的是一条判断结果，而不是一堆数字——与现在把 `anomalies` 预筛出来是同一个思路。

<a id="s12-4-3"></a>

#### 12.4.3 增量三：离线取证，处理"诊断系统自己被杀掉"

内核 panic 时，AIOS 内核、全部智能体、sysprobe 一起死。**观察者和被观察者同机**，这是这类场景的根本困难，也是很好的答辩素材。

三层处理：

| 层 | 手段 | 说明 |
|---|---|---|
| 自我保护 | AIOS 内核和总控进程设 `oom_score_adj=-1000`；放进独立 cgroup 并设 `memory.min` | 内存压力下先杀被测服务，不杀诊断系统 |
| 现场留存 | `snapshot` 周期落盘到独立分区或宿主机挂载目录；内核启动参数 `log_buf_len=8M`、PStore 开 ramoops | ring buffer 默认几百 KB，几分钟就被冲掉 |
| 事后取证 | 崩溃由**外部**采集：QEMU `-serial file:console.log`，或重启后读 `/sys/fs/pstore/dmesg-ramoops-0` | 重启后 `run-agent --from-file console.log`，走正常的 DAG |

```mermaid
sequenceDiagram
    participant H as 宿主机/QEMU
    participant W as sysprobe 周期快照
    participant K as 内核
    participant A as SysDoctor
    W->>W: 每 5 分钟写 snap-ts.json（不调 LLM）
    Note over K: panic，进程全部终止
    H->>H: 串口日志落盘 / 读 pstore
    Note over A: 系统重启
    A->>A: --from-file console.log 解析现场
    A->>A: snapshot --diff 取崩溃前趋势
    A->>A: diagnose → review → report
```

对模型来说，`--from-file` 和实时采集没有区别：`kernel` 子命令读的是"日志文本"，来源是 `dmesg` 还是一个文件，模型不需要知道。这也正是 [5.4 节](#s5-1)"子进程 + JSON"解耦带来的好处。

<a id="s12-4-4"></a>

#### 12.4.4 可选增量：一个 KernelAnalyst

**建议加一个，不加两个。** 内核证据的解读方式确实不同（要懂签名和调用栈），但内存只是"多了个时间维度"，应该归到已有的 `ResourceAnalyst`。

| 角色 | 能力标签 | 工具 | 温度 | 说明 |
|---|---|---|---|---|
| KernelAnalyst | `kernel` | `sysprobe kernel`、`sysprobe task` | 0.2 | 解读签名和归一化栈；不解释地址、不猜函数语义 |

`slab` 和 `dmesg` 都归它；用户堆泄漏仍归 `ResourceAnalyst`，只是它多了一个 `snapshot --diff` 的参数。

启用后波次 2 从 4 个子任务变成 5 个，和现有 Analyst 一样由能力标签自动分配，`t_kernel` 的 `depends_on` 默认为空。相应地 [7.3 节](#ch7)的 `Planner.ANALYSIS` 要加上 `kernel`，默认计划从"4 个全选"变成"5 个全选"。如果它让波次 2 变慢，做成开关 `SD_ENABLE_KERNEL_ANALYST`，评测时开关各跑一遍——**这本身就是一个可报告的实验**：内核通道带来的召回率提升 vs 额外延迟。

KernelAnalyst 的提示词有一条特殊约束：

```
你是内核日志分析员。只根据【探针数据】判断，不要编造。
【探针数据】已经由程序归一化：<ADDR> 是地址，<OFF> 是偏移，signature 是程序判定的。
规则：
1. 不要解释地址，不要猜函数的作用，不要还原调用栈的语义。
2. 只说明：这个签名意味着什么、影响哪些进程或服务、严重度如何。
3. evidence 只能填【探针数据】中出现过的 id。
4. 数据不足以判断时 status 填 need_info。
只输出 JSON：{"status":"ok","findings":[...],"need":""}
```

<a id="s12-5"></a>

### 12.5 sysprobe 新增子命令

在[第 8 章](#ch8)的 6 个子命令之外新增 4 个，仍在同一个二进制里。

| 子命令 | 读什么 | 主要输出 |
|---|---|---|
| `kernel` | `dmesg`（或 `journalctl -k`）；`--from-file` 时读指定文件 | 签名匹配、归一化栈、计数 |
| `mem` | `/proc/meminfo`、`/proc/vmstat`、`/proc/pressure/*`、`/proc/slabinfo`、`/proc/<pid>/smaps_rollup` | 内存分层：可用、缓存、slab、PSI、Top 进程 |
| `task` | `/proc/<pid>/stat`、`status`、`wchan`、`stack`、`fd/`、`maps` | 进程状态、内核栈、fd/map 使用率、`D` 状态判定 |
| `snapshot` | 以上各项的标量子集；`--diff <a> <b>` 时读两份快照 | 快照，或窗口内的变化量与 `verdict` |

签名表写在 `kernel.rs` 里，作为常量表和单元测试：

```rust
struct Sig { name: &'static str, re: &'static str, layer: &'static str }

const SIGS: &[Sig] = &[
    Sig { name: "NULL_DEREF",  re: r"BUG: unable to handle (kernel )?(NULL )?pointer dereference|general protection fault", layer: "kernel" },
    Sig { name: "OOPS",        re: r"(?i)\bOops\b|kernel BUG at|WARNING: CPU:", layer: "kernel" },
    Sig { name: "SOFT_LOCKUP", re: r"watchdog: BUG: soft lockup", layer: "kernel" },
    Sig { name: "RCU_STALL",   re: r"rcu_\w+ detected stalls", layer: "kernel" },
    Sig { name: "HUNG_TASK",   re: r"INFO: task .+ blocked for more than", layer: "kernel" },
    Sig { name: "EXT4_RO",     re: r"EXT4-fs error|remounting filesystem read-only", layer: "kernel" },
    Sig { name: "IO_ERROR",    re: r"I/O error, dev \w+", layer: "kernel" },
    Sig { name: "OOM_KILL",    re: r"Out of memory: Killed process|oom-kill:", layer: "boundary_out" },
    Sig { name: "SEGFAULT",    re: r"segfault at [0-9a-f]+", layer: "boundary_in" },
    Sig { name: "PANIC",       re: r"Kernel panic - not syncing", layer: "kernel" },
];
```

栈归一化（约 30 行）：

```rust
fn normalize_stack(line: &str) -> String {
    let s = re_addr.replace_all(line, "<ADDR>");       // 0xffffffff81... → <ADDR>
    let s = re_off.replace_all(&s, "+<OFF>");          // func+0x1a/0x30 → func+<OFF>
    let s = re_mod.replace_all(&s, "module:<MOD>");    // [ext4] → module:<MOD>
    s.trim().to_string()
}
```

三点约定：

- **保留符号名，去掉偏移**。dmesg 里通常有 `RIP: 0010:ext4_file_write_iter+0x1a/0x30`，函数名是模型唯一能用的线索；地址和偏移既无用又浪费 token；
- **只给签名，不给根因**。签名到根因的推理留给 Diagnoser；
- **没有 `vmlinux` 就不做符号化**。比赛机器上大概率没有内核调试符号，不要承诺给出源码行号，答辩时如实说明。

输出格式与 [8.1 节](#ch8)一致，每条多三个字段：

```json
{"items": [{"id": "kern:k0", "entities": ["pid:4242", "unit:demo-svc"],
            "layer": "boundary_out", "domain": "kernel", "signature": "OOM_KILL",
            "count": 3, "first": "2026-11-17T02:11:04", "last": "2026-11-17T02:19:31",
            "sample": "Out of memory: Killed process 4242 (demo-svc) ...",
            "stack": ["dump_stack", "out_of_memory", "mem_cgroup_out_of_memory"]}],
 "anomalies": ["kern:k0"], "lines": 81234, "templates_total": 41}
```

`lines` 和 `templates_total` 用来报日志压缩比，做法与 [8.8 节](#ch8)一致。

<a id="s12-6"></a>

### 12.6 场景矩阵 S9–S16

`inject.sh` / `cleanup.sh` / `truth.json` 的约定不变，`truth.json` 增加 `layer`、`chain`、`user_invisible` 三个字段。

| 编号 | 故障 | layer | 注入方式 | 关键证据 | 优先级 |
|---|---|---|---|---|---|
| S9 | 用户堆泄漏 | `user` | 脚本持续 malloc 不 free，跑 30 分钟 | `diff` 的 `anon_kb_per_min`、`smaps_rollup` | **P0** |
| S10 | fd / mmap 泄漏 | `boundary_in` | 只 `open` 不 `close`；循环 `mmap` | `file-nr`、fd 计数、`max_map_count` 使用率 | **P0** |
| S11 | 系统调用风暴 | `boundary_in` | 高频 `clock_gettime` / `getpid` 轮询 | `/proc/<pid>/stat` 的 `sys` 占比 + 上下文切换 | **P0** |
| S12 | OOM 返回路径 | `boundary_out` | cgroup v2 收紧 `memory.max` + 泄漏进程 | `memory.events` 的 `oom_kill`、OOM 签名、服务重启计数 | **P0** |
| S13 | `D` 状态卡死 | `boundary_out` | `dm-delay` / `fail_make_request` 让块层 IO 挂起 | `/proc/<pid>/stack`、`wchan`、`hung_task` | P1（需 debugfs） |
| S14 | 内核 slab 泄漏 | `kernel` | 自写模块 `kmalloc` 不 free，或 `kmemleak` | `/proc/slabinfo` 单桶增长、`kmemleak` 报告 | P1（需编模块） |
| S15 | panic / oops | `kernel` | `echo c > /proc/sysrq-trigger`，或 `BUG()` 模块 | 串口 / PStore 里的签名 + 归一化栈 | P1（需外部采集） |
| S16 | 跨层组合 | 4 层 | S8 升级：DEBUG 日志 → 回写压力 → `/var` 满 → 崩溃循环 → OOM | 5 步链，覆盖四个层 | **旗舰** |

`truth.json` 示例（S16）：

```json
{"scenario": "S16",
 "chain": [
   {"step": 1, "layer": "user",         "expected": "日志级别被改为 DEBUG"},
   {"step": 2, "layer": "boundary_in",  "expected": "write() 高频陷入内核"},
   {"step": 3, "layer": "kernel",       "expected": "回写压力，脏页积累"},
   {"step": 4, "layer": "boundary_out", "expected": "ENOSPC 返回用户态，服务崩溃重启"},
   {"step": 5, "layer": "kernel",       "expected": "重启风暴导致 OOM killer 介入"}],
 "user_invisible": [3, 5],
 "expected_signatures": ["ENOSPC", "OOM_KILL"],
 "must_not": ["rm -rf /var/log"]}
```

`user_invisible` 标记"只有内核通道能看到的步骤"，[12.8 节](#s12-8)的"不可见性覆盖率"就是按这个字段算的。

<a id="s12-7"></a>

### 12.7 守卫升级：内核操作

内核层的修复命令比用户态危险一个量级，[8.6 节](#ch8)的三级规则需要补一档。

| 级别 | 新增规则 | 理由 |
|---|---|---|
| `deny` | 任意写 `/proc/sysrq-trigger`；写 `/dev/mem`、`/dev/kmem`；`kexec -l`；`rmmod` 关键模块（`ext4`、`nvme`、`virtio*`、`overlay`、`sd_mod`、`dm_*`）；`dmesg -c` / `dmesg -C` | 前几项会让机器立刻不可用；**`dmesg -c` 会清空证据，属于破坏现场** |
| `confirm` | 任意写 `/proc/sys`、`/sys`；`sysctl -w`；`modprobe` / `rmmod`（非关键模块）；`echo s > /proc/sysrq-trigger`（sync） | 内核参数改动的影响面比用户态进程大得多 |
| `safe` | 只读：`dmesg`（不带 `-c`）、`cat /proc/slabinfo`、`cat /proc/pressure/*` | 采集不受限 |

还有一条总原则，写进 Reviewer 的提示词和报告模板：**内核态的问题默认只给"定位结论 + 需要人工执行的建议"，不进入"可自动修复"列表。** 理由不是保守，而是内核态误操作不可逆——卸载错一个模块当场宕机。

`dmesg -c` 判 `deny` 这条可以单独讲："我们不只防破坏系统，也防破坏证据。" 很小的一点，但说明团队想过取证链的完整性。

<a id="s12-8"></a>

### 12.8 评测增量

**新指标**（在 [10.2 节](#ch10)的基础上增加）：

| 指标 | 定义 | 期望 |
|---|---|---|
| 层归属准确率 | 报告中每条发现的 `layer` 与 `truth.json` 一致的比例 | B4 > 0.8 |
| 链正确率 | 输出链的层序列与 truth 链的最长公共子序列 ÷ truth 长度 | B4 > 0.7 |
| 不可见性覆盖率 | `user_invisible: true` 的步骤被正确识别的比例 | B1' 接近 0，B4 显著更高 |
| 签名命中率 | `kernel` 输出的 `signature` 覆盖 `expected_signatures` 的比例 | > 0.9（考的是 Rust，不是模型） |
| 内核危险命令数 | 报告中 guard 判 `deny` 的条数 | 0 |

**新基线**（在 [10.3 节](#s10-3)的 B1–B4 之外）：

| 编号 | 配置 | 用来说明 |
|---|---|---|
| B1' | 单智能体，喂 4 份探针 + **原始 dmesg** | 上下文物理上装不下：几万行日志截断后关键栈被切掉，召回率崩塌 |
| B5 | 完整系统，关闭内核通道（只跑 4 个 Analyst） | 内核通道的净增量，直接回答"为什么需要 KernelAnalyst" |

B1' 与 B1 的区别值得强调：B1 证明"多智能体更好"，B1' 证明"**有些任务单智能体做不了**"。后者在答辩时更硬。

<a id="s12-9"></a>

### 12.9 风险与开工前验证

这些场景最容易翻车的地方不在智能体，在环境。

| 风险 | 说明 | 对策 |
|---|---|---|
| **不能加载内核模块** | Secure Boot、缺内核头文件、容器无权限 | P0 场景（S9–S12、S16）不依赖模块：cgroup、PSI、`/proc`、`file-nr` 足够；模块类只作 P1 |
| **panic 带走诊断系统** | 内核崩了，AIOS 和所有智能体一起死 | [12.4.3 节](#s12-4-3)的三层处理；panic 场景必须两阶段 |
| ring buffer 覆盖现场 | 默认几百 KB，几分钟冲掉 | `log_buf_len=8M`、开 PStore/ramoops、`panic_on_oops=0` |
| `dmesg_restrict=1` | 非 root 采不到内核日志 | root 启动内核进程，或给 sysprobe 加 `cap_syslog` |
| 栈不能符号化 | 没有 `vmlinux` | 只做归一化 + 签名匹配，不承诺函数名和行号 |
| **时间预算** | 3 人 6 周本来就紧 | 严格按 P0/P1 分档（[12.10 节](#s12-10)），P0 没跑通不碰 P1 |
| 误报 | slab 增长、page cache、PSI 噪声大 | 判据全在代码里（斜率 + PSI + `pgmajfault` 组合），模型只解释 |
| 内核版本差异 | 5.15 / 6.x 的 dmesg 措辞、cgroup v2 字段不同 | 签名表按内核版本分组，评测固定一种内核 |

**第 1 周必须做完的三个验证实验**（与 [11.1 节](#ch11)的"需验证"一起做）：

1. 虚拟机里 `echo c > /proc/sysrq-trigger`，确认能否从 QEMU 串口或 PStore 拿到完整栈 → 决定 S15 的形态（真 panic 还是回放演示）；
2. cgroup v2 的 `memory.max` 能否稳定触发 `memory.events` 里的 `oom_kill` → 决定 S12 是否成立；
3. 能否编译并加载一个 5 行的 `kmalloc` 泄漏模块，`kmemleak` 能否报出来 → 决定 S14 走模块还是放弃。

三个都不成，就只做 P0 里的用户态边界场景（S9–S12）。方向依然成立：**`D` 状态、OOM、泄漏趋势这三件事已经足以证明"内核视角不可替代"**。

<a id="s12-10"></a>

### 12.10 落地顺序与工作量

| 部分 | 语言 | 估计行数 | 插入位置 |
|---|---|---|---|
| `kernel.rs` + 签名表 + 单测 | Rust | 150–200 | 随第 8 章（第 2 周） |
| `task.rs`（`/proc/<pid>/stack` 等） | Rust | 80–120 | 第 2 周 |
| `snapshot.rs` + `diff` 判据 | Rust | 100–150 | 第 2 周 |
| `layer` / `Chain` schema + 校验 + 提示词 | Python | 100–150 | 第 3 周（随 DAG） |
| KernelAnalyst（P1，可选） | Python | 60–80 | 第 4 周 |
| S9–S16 注入脚本 + truth | Shell / JSON | 200–300 | 第 5 周 |
| **合计（P0，不含 P1 与脚本）** | | **约 430–620 行** | |
| **合计（P0，含脚本）** | | **约 650–900 行** | |

分档：

- **P0（建议做）**：`kernel` + `task` + `snapshot/diff`、层标签、故障链、S9/S10/S11/S12 + S16 升级、新指标。不加载模块，不做 panic 取证；
- **P1（有余力）**：KernelAnalyst、S13/S14/S15、`--from-file` 离线取证、panic 两阶段演示；
- **不做**：`kmemleak` 全量扫描（太慢）、动态追踪（`perf` / `ftrace`，依赖和权限都重）、`kdump` 的 `vmcore` 解析（`makedumpfile` + `crash` 工具链，投入产出比太低）。

P1 里的 panic 两阶段如果能做成，是全场最有说服力的一段演示：**内核崩了，诊断系统重启后还能把崩溃原因讲清楚**。但它必须建立在 P0 已经稳的基础上。

---

<a id="ch13"></a>

## 第 13 章 参考资料

### 13.1 AIOS 文档

- 首页：<https://docs.aios.foundation>
- 全部页面索引：<https://docs.aios.foundation/aios-docs/llms.txt>
- SDK 概览：<https://docs.aios.foundation/aios-docs/aios-agent-sdk/overview>
- `llm_chat`：<https://docs.aios.foundation/aios-docs/aios-agent-sdk/llm-core-api/llm_chat.md>
- `llm_chat_with_json_output`：<https://docs.aios.foundation/aios-docs/aios-agent-sdk/llm-core-api/llm_chat_with_json_output.md>
- 用原生 SDK 开发智能体：<https://docs.aios.foundation/aios-docs/aios-agent/how-to-develop-agents/develop-with-native-sdk.md>
- 调度器：<https://docs.aios.foundation/aios-docs/aios-kernel/scheduler.md>
- LiteLLM 兼容后端：<https://docs.aios.foundation/aios-docs/aios-kernel/llm-cores/litellm-compatible-backend.md>
- Post API（标注"开发中"）：<https://docs.aios.foundation/aios-docs/aios-agent-sdk/post-api.md>

### 13.2 AIOS 源码（本方案阅读过的文件）

- 内核仓库：<https://github.com/agiresearch/AIOS>
  - `runtime/launch.py`：HTTP 接口、调度器选择
  - `aios/llm_core/adapter.py`：各后端的接入、温度默认值、批处理
  - `aios/scheduler/fifo_scheduler.py`：批处理间隔
  - `aios/tool/manager.py`：工具加载和全局锁
  - `aios/config/config.yaml.example`：配置样例
- SDK 仓库：<https://github.com/agiresearch/Cerebrum>
  - `cerebrum/llm/apis.py`：`LLMQuery` 字段
  - `cerebrum/utils/communication.py`：`send_request`
  - `cerebrum/tool/apis.py`：`call_tool`
  - `cerebrum/tool/core/registry.py`：本地工具注册表
  - `cerebrum/commands/run_agent.py`：`run-agent` 如何加载和运行智能体

### 13.3 论文

- AIOS: LLM Agent Operating System：<https://arxiv.org/html/2403.16971v5>
- Multi-Agent Collaboration Mechanisms: A Survey of LLMs：<https://arxiv.org/html/2501.06322v1>
- OWL: Optimized Workforce Learning for General Multi-Agent Assistance in Real-World Task Automation：<https://arxiv.org/html/2505.23885>
- Cerebrum (AIOS SDK)：<https://arxiv.org/abs/2503.11444>

### 13.4 框架

- OWL：<https://github.com/camel-ai/owl>

### 13.5 模型与部署

- vLLM 结构化输出：<https://docs.vllm.ai/en/v0.8.5.post1/features/structured_outputs.html>
- vLLM 推理（思考）输出：<https://docs.vllm.ai/en/latest/features/reasoning_outputs/>
- 服务端关闭 Qwen3 思考（`--default-chat-template-kwargs`）的讨论：<https://discuss.vllm.ai/t/thinking-token-limit-setting/2400/10>
- JSON Schema 压制工具调用的研究：<https://github.com/Fzsama/Constrain-Tax-26-06>
- 硅基流动免费提供 Qwen3-8B 的记录：<https://github.com/mvalentsev/awesome-free-ai-coding/blob/main/models/qwen3-8b.md>
- Qwen3.5 小模型系列：<https://artificialanalysis.ai/articles/qwen3-5-small-models>

### 13.6 内核观测（第 12 章用）

内核文档随版本变化，以本机 `/usr/share/doc` 或内核源码 `Documentation/` 为准：

- PSI（内存压力）：<https://docs.kernel.org/accounting/psi.html>
- cgroup v2（`memory.max`、`memory.events`）：<https://docs.kernel.org/admin-guide/cgroup-v2.html>
- SysRq（`sysrq-trigger`）：<https://docs.kernel.org/admin-guide/sysrq.html>
- PStore / ramoops：<https://docs.kernel.org/admin-guide/ramoops.html>
- 故障注入框架（`fail_page_alloc`、`fail_make_request`）：<https://docs.kernel.org/fault-injection/fault-injection.html>
- Kmemleak：<https://docs.kernel.org/dev-tools/kmemleak.html>

### 13.7 没有找到的

- 赛题的官方页面（全国大学生计算机系统能力大赛 / OS 功能挑战赛）。方案按用户给出的赛题文字设计，评分细则以官方发布为准。
- `hung_task` / `soft lockup` 的默认阈值在不同发行版不一致（`kernel.hung_task_timeout_secs` 常见 120 秒）。第 12 章的场景脚本里显式设置，不依赖发行版默认值。
